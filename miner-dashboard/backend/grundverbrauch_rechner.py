# -*- coding: utf-8 -*-
"""Grundverbrauchsrechner: nur rechnen, nichts schalten.

Empfohlener Dauer-Netzbezug, damit der Speicher auf Sicht den Stand hält.
Grundlage ist der Grundverbrauch (Betrieb minus Miner), nicht der Verbrauch
an Tagen, an denen Miner liefen. Zusätzlich zählt nur die Leistung der Miner,
die hier als durchgehend angenommen sind.

Bewusst nicht verwendet, weil es von der Realität abweicht:
- Gesamtverbrauch inklusive Miner
- gemessener Netzbezug als Untergrenze
- Monatsmittel-PV als Lückenfüller (energy_stats_30d ist kein Tagesarchiv)
- lineare Hochrechnung der heutigen PV auf 24 Stunden
- angebrochene Tage mit zu wenigen Messstunden im Zukauf.
  Die Jahreskurve zeigt sie mit der gemessenen kWh, damit ein Ausfall kein Loch wird.
"""
from __future__ import annotations

import json
import math
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_lock = threading.Lock()

HOURS = 24
MIN_HOURS = 18
MIN_PV_DAYS = 3
LOOKBACK_RATE = 7
LOOKBACK_CHART = 30
BASE_ARCHIVE_DAYS = 366
YEAR_DAYS = 365
DAILY_STEP_REL = 0.08
DAILY_STEP_ABS = 0.15
# Der Tageswert bleibt stehen und wird höchstens alle 10 Stunden nachgezogen,
# zusätzlich beim Kalendertag. So folgt der Zukauf Wetter und Speicher, ohne zu zittern.
DAILY_REFRESH = timedelta(hours=10)
MODES = ("continuous", "off")
WEATHER_FORECAST_DAYS = 7
# Leichte Anhebung des empfohlenen Zukaufs bei schlechter werdender Woche (Anteil × Score).
WEATHER_BUMP_FRAC = 0.12
SOC_HOLD_HORIZONS = (24, 48)
# Dauer-Zukauf: Speicherziel, drei Tage, morgige Prognose, Minsock-Boden.
PURCHASE_SOC_TARGET = 63.0
PURCHASE_SOC_DEADBAND = 3.0
PURCHASE_SOC_HOURS = 168.0
PURCHASE_HIST_HOURS = 72.0
PURCHASE_SOC_LIMIT = 0.25
PURCHASE_HIST_LIMIT = 0.15
PURCHASE_FCST_MIN = -0.30
PURCHASE_FCST_MAX = 0.50
PURCHASE_FLOOR_EFF = 0.95
PURCHASE_FLOOR_SKIP_KWH = 0.4
PURCHASE_STEP_KW = 0.05
PURCHASE_MAX_KW = 2.0
PURCHASE_PV_HOUR_KWH = 0.1
# Nachtstunden ohne PV-Kurve: 18 bis 6 Uhr, 13 Stunden.
NIGHT_SPAN_HOURS = 13.0
NIGHT_LOOKBACK_DAYS = 7
# Sicherheitsfeld greift früher: zusätzlicher Puffer über dem 35-Prozent-Boden.
SAFETY_NIGHT_RESERVE_PCT = 5.0
# Angezeigter Zukauf aus den ersten drei Kalendertagen des Monats.
MONTH_OPEN_DAYS = 3
MONTH_SHAPE_LIMIT = 0.12
# Heller Tag im Fenster 8–17 Uhr: shortwave/800 liegt im Mittel bei etwa 0,45, nicht bei 1.
CLEAR_DAYLIGHT_SUN = 0.45
WEATHER_SWING = 0.50
WEATHER_FACTOR_MIN = 0.85
WEATHER_FACTOR_MAX = 1.35
# Dauer-Zukauf voraus: Lastmischung, zwei Plateaus, Glättung.
FORWARD_LOOKBACK_DAYS = 7
# Tag-Gutschrift: noch erwarteter Rest von heute voll, morgen 0,6, übermorgen 0,4.
# Dieselbe Mischung gilt für Empfohlener Zukauf und Rest der letzten Tage.
FORWARD_PV_TODAY_W = 1.0
FORWARD_PV_TOMORROW_W = 0.6
FORWARD_PV_DAY_AFTER_W = 0.4
FORWARD_RELIEF_DAYS = 2.0
# Lineares Pufferband über dem Min-SoC, in Prozentpunkten.
# Am Min-SoC ist der Zuschlag die volle Basislast, bei +5 % die Hälfte, ab +10 % null.
# Die harte Wand für den Rest der letzten Tage liegt an der Oberkante dieses Bands.
FORWARD_BUFFER_BAND_PCT = 10.0
# Regler nur für den Rest der letzten Tage. Der empfohlene Zukauf liest sie nicht.
REST_SOC_SETPOINT_DEFAULT = 45.0
REST_SOC_SETPOINT_MIN = 30.0
REST_SOC_SETPOINT_MAX = 95.0
REST_BV_RISK_MAX = 100.0
REST_TOTAL_RISK_DEFAULT = 100.0
REST_TOTAL_RISK_MAX = 200.0
# Schlechtes Wetter: linearer Sicherheitszuschlag auf den Rest, gleichmäßig über 24 h.
# Deckel ist pro Steuerung einstellbar (targets.rest_weather_buffer_max_kw).
# Nie höher als der Raum bis zum gleitenden SoC-Soll. Schönes Wetter: 0.
REST_WEATHER_BUFFER_DEFAULT_KW = 0.5
REST_WEATHER_BUFFER_LIMIT_KW = 5.0
# Normal 50/35/15. Liegt die 48-Stunden-Last über dem 1,5-fachen des Wochentags: 70/20/10.
FORWARD_RECENT_WEIGHT = 0.50
FORWARD_WEEKDAY_WEIGHT = 0.35
FORWARD_WEEK_WEIGHT = 0.15
FORWARD_SURGE_RATIO = 1.5
FORWARD_SURGE_RECENT_WEIGHT = 0.70
FORWARD_SURGE_WEEKDAY_WEIGHT = 0.20
FORWARD_SURGE_WEEK_WEIGHT = 0.10
# Anteil der Lücke je Rechenintervall. Der Relativanteil bezieht sich auf die
# Lücke und wird nicht auf den Absolutwert zurückgeklemmt. Der Absolutwert ist
# nur die Untergrenze, sobald mindestens ein Intervall vergangen ist.
# Kleiner Anteil: Zielwert zum ersten Mal. Großer Anteil: derselbe Rohwert liegt
# schon an, die Anzeige ist abgehängt (floored) oder der Speicher ist unter dem Mindest-SoC.
FORWARD_SMOOTH_REL = 0.25
FORWARD_SMOOTH_FAST_REL = 0.70
FORWARD_SMOOTH_ABS = 0.10
FORWARD_SMOOTH_EMERGENCY_ABS = 0.15
FORWARD_DEADBAND_KW = 0.05
# Neu rechnen jede Minute, damit ein bestätigter Abstand in wenigen Minuten zu ist.
# Kein zweistündiges Festhalten des angezeigten Solls.
FORWARD_REFRESH = timedelta(minutes=1)
FORWARD_REFRESH_SEC = int(FORWARD_REFRESH.total_seconds())
MIN_SOC_HARD_LOW = 30.0
MIN_SOC_HARD_HIGH = 35.0
# Sicherheitszuschlag: Ist-Fenster gegen Historie, Defizit / Teiler, kumulativ.
# Takt ist frei in Minuten (Stunden werden auf Minuten umgerechnet).
# Teiler verteilt den Zuschlag (Standard 24 = über einen Tag).
# Getrennt vom normalen Dauer-Zukauf.
SAFETY_INTERVAL_DEFAULT_MINUTES = 60
SAFETY_INTERVAL_MIN_MINUTES = 1
SAFETY_INTERVAL_MAX_MINUTES = 7 * 24 * 60
SAFETY_DIVISOR_DEFAULT = 24.0
SAFETY_DIVISOR_MIN = 1.0
SAFETY_DIVISOR_MAX = 168.0
SAFETY_HISTORY_DAYS = 7


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _state_path(base_dir: str):
    from control_algorithm.paths import energy_file

    return energy_file(base_dir, "grundverbrauch_rechner.json")


PV_ESTIMATE_MODE_PV = "pv"
# Kumuliert bis zur laufenden Stunde, nicht stundenweise.
# 50 % Abstand zur Historie → Musterschätzung. Unter 35 % wieder die Schaltprognose.
# 40 % der Historie oder weniger → heute wird nichts mehr erzeugt, bis Tagesende.
ANOMALY_PATTERN_DEVIATION = 0.50
ANOMALY_PATTERN_RELEASE = 0.35
ANOMALY_ZERO_RATIO = 0.40
ANOMALY_MIN_HOUR = 9
ANOMALY_MIN_HIST_KWH = 5.0


def normalize_pv_estimate_mode(raw: Any) -> str:
    """Eine Quelle: die PV-Prognose des Steuerungsalgorithmus. Alte Werte werden verworfen."""
    del raw
    return PV_ESTIMATE_MODE_PV


def default_targets() -> Dict[str, Any]:
    return {
        "soc_hold_enabled": False,
        "soc_hold_percent": 5.0,
        "soc_hold_horizon_hours": 24,
        "weather_adjust_enabled": True,
        # Sicherheitsalgorithmus: Takt und Teiler sind hier einstellbar.
        "safety_enabled": True,
        "safety_interval_minutes": SAFETY_INTERVAL_DEFAULT_MINUTES,
        "safety_divisor": SAFETY_DIVISOR_DEFAULT,
        # Nur Rest der letzten Tage. 100 % Gesamtrisiko = Faktor 1.
        "rest_soc_setpoint_percent": REST_SOC_SETPOINT_DEFAULT,
        "rest_bv_risk_tomorrow_percent": 0.0,
        "rest_bv_risk_day_after_percent": 0.0,
        "rest_total_risk_percent": REST_TOTAL_RISK_DEFAULT,
        "rest_weather_buffer_max_kw": REST_WEATHER_BUFFER_DEFAULT_KW,
        # None = Mindest-SoC der Steuerung. Eine Zahl gilt nur für diesen Rechner.
        "purchase_min_soc_percent": None,
    }


def normalize_safety_interval_minutes(raw: Any) -> int:
    """Freier Takt in Minuten. Stunden-Eingaben vorher mit 60 multiplizieren."""
    try:
        value = int(round(float(raw)))
    except (TypeError, ValueError):
        return SAFETY_INTERVAL_DEFAULT_MINUTES
    if value < SAFETY_INTERVAL_MIN_MINUTES or value > SAFETY_INTERVAL_MAX_MINUTES:
        return SAFETY_INTERVAL_DEFAULT_MINUTES
    return value


def safety_interval_minutes_from_input(
    value: Any,
    unit: Any = "minutes",
) -> int:
    """Zahlfeld plus Einheit → Minuten. unit: minutes|hours bzw. Minute(n)|Stunde(n)."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return SAFETY_INTERVAL_DEFAULT_MINUTES
    unit_s = str(unit or "minutes").strip().lower()
    if unit_s in ("h", "hour", "hours", "stunde", "stunden"):
        amount = amount * 60.0
    return normalize_safety_interval_minutes(amount)


def normalize_safety_divisor(raw: Any) -> float:
    """Teiler für das Defizit. Standard 24 (über einen Tag verteilt)."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return SAFETY_DIVISOR_DEFAULT
    if value < SAFETY_DIVISOR_MIN or value > SAFETY_DIVISOR_MAX:
        return SAFETY_DIVISOR_DEFAULT
    return value


def _empty_safety_state() -> Dict[str, Any]:
    return {
        "cumulative_kw": 0.0,
        "last_window_end": None,
        "last_actual_kw": None,
        "last_history_kw": None,
        "last_deficit_kw": None,
        "last_step_kw": None,
        "updated_at": None,
    }


def _empty_state() -> Dict[str, Any]:
    return {
        "assumptions": {},
        "recommendation": {},
        "base_archive": [],
        "targets": default_targets(),
        "weather_cache": {},
        "safety": _empty_safety_state(),
    }


def _load_state(path) -> Dict[str, Any]:
    if not path.is_file():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    data.setdefault("assumptions", {})
    data.setdefault("recommendation", {})
    data.setdefault("base_archive", [])
    data.setdefault("targets", default_targets())
    data.setdefault("weather_cache", {})
    targets = dict(default_targets())
    raw_targets = data.get("targets") if isinstance(data.get("targets"), dict) else {}
    targets.update({k: raw_targets[k] for k in targets if k in raw_targets})
    targets["soc_hold_enabled"] = bool(targets.get("soc_hold_enabled"))
    targets["weather_adjust_enabled"] = bool(targets.get("weather_adjust_enabled", True))
    targets.pop("pv_estimate_mode", None)
    targets["safety_enabled"] = bool(targets.get("safety_enabled", True))
    try:
        targets["soc_hold_percent"] = max(1.0, min(95.0, float(targets.get("soc_hold_percent", 5.0))))
    except (TypeError, ValueError):
        targets["soc_hold_percent"] = 5.0
    try:
        horizon = int(targets.get("soc_hold_horizon_hours", 24))
    except (TypeError, ValueError):
        horizon = 24
    targets["soc_hold_horizon_hours"] = 48 if horizon >= 48 else 24
    targets["safety_interval_minutes"] = normalize_safety_interval_minutes(
        targets.get("safety_interval_minutes")
    )
    targets["safety_divisor"] = normalize_safety_divisor(targets.get("safety_divisor"))
    targets.pop("pv_estimate_mode", None)
    targets["rest_soc_setpoint_percent"] = normalize_rest_soc_setpoint(
        targets.get("rest_soc_setpoint_percent")
    )
    targets["rest_bv_risk_tomorrow_percent"] = normalize_rest_bv_risk(
        targets.get("rest_bv_risk_tomorrow_percent")
    )
    targets["rest_bv_risk_day_after_percent"] = normalize_rest_bv_risk(
        targets.get("rest_bv_risk_day_after_percent")
    )
    targets["rest_total_risk_percent"] = normalize_rest_total_risk(
        targets.get("rest_total_risk_percent")
    )
    targets["rest_weather_buffer_max_kw"] = normalize_rest_weather_buffer_max_kw(
        targets.get("rest_weather_buffer_max_kw")
    )
    targets["purchase_min_soc_percent"] = normalize_purchase_min_soc(
        targets.get("purchase_min_soc_percent")
    )
    data["targets"] = targets
    if not isinstance(data.get("safety"), dict):
        data["safety"] = _empty_safety_state()
    return data


def _save_state(path, state: Dict[str, Any]) -> None:
    """Schreibt den Stand. Ein schon gespeicherter Takt bleibt, auch wenn der
    laufende Bericht ihn nicht angefasst hat.
    """
    incoming = state.get("targets") if isinstance(state.get("targets"), dict) else {}
    if path.is_file() and incoming:
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            previous = {}
        old_targets = previous.get("targets") if isinstance(previous, dict) else None
        if isinstance(old_targets, dict):
            merged = dict(old_targets)
            merged.update(incoming)
            state["targets"] = merged
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def _iso_week_id(d: date) -> str:
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _next_week_date(d: date) -> str:
    days = (7 - d.weekday()) % 7
    if days == 0:
        days = 7
    return (d + timedelta(days=days)).isoformat()


def daylight_hours_for_extra() -> int:
    """Sonnenstunden derselben Kurve wie spread_daily_kwh: 6 bis 18 Uhr."""
    return sum(1 for hour in range(HOURS) if 6 <= hour <= 18)


def mehrbedarf_window_hours(now: Optional[datetime] = None) -> float:
    """Stunden von jetzt bis morgen Mitternacht, also Ende des morgigen Tages.

    Der Mehrbedarf gilt für den ganzen morgigen Tag. Die Sicherheitsanzeige
    verteilt ihn auf das Fenster, das jetzt schon angefangen hat und morgen
    um 24 Uhr endet.
    """
    moment = now if isinstance(now, datetime) else datetime.now()
    end = datetime.combine(moment.date() + timedelta(days=2), datetime.min.time())
    return max(0.0, (end - moment).total_seconds() / 3600.0)


def mehrbedarf_day_share_kw(mehrbedarf_kw: Optional[float], now: Optional[datetime] = None) -> float:
    """Mehrbedarf in kW geteilt durch die Stunden bis morgen Mitternacht.

    100 kW um 20:54 sind etwa 100 / 27,1. Nur die Sicherheitsfelder sehen das.
    """
    try:
        kw = float(mehrbedarf_kw) if mehrbedarf_kw is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    if kw <= 0:
        return 0.0
    hours = mehrbedarf_window_hours(now)
    if hours <= 0:
        return 0.0
    return kw / hours


def mehrbedarf_for_deviation_kw(
    request_kw: Optional[float],
    override_kw: Optional[float],
    coverage_kwh: Optional[float],
) -> float:
    """kW, die der Mehrbedarf zur Abweichung beiträgt.

    Deckt die Tagesenergie aus PV-Vertrauen und Speicherentlastung den Wunsch,
    setzt die Rechnung 0. Eine Übersteuerung gilt exakt in kW, ohne Verteilung
    auf 24 Stunden.
    """
    if override_kw is not None and override_kw != "":
        try:
            forced = float(override_kw)
        except (TypeError, ValueError):
            forced = None
        if forced is not None and forced >= 0:
            return round(forced, 3)
    try:
        requested = float(request_kw) if request_kw is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    if requested <= 0:
        return 0.0
    hours = daylight_hours_for_extra()
    if hours <= 0:
        return 0.0
    try:
        cover = float(coverage_kwh) if coverage_kwh is not None else 0.0
    except (TypeError, ValueError):
        cover = 0.0
    cover = max(0.0, cover)
    need_kwh = requested * hours
    if cover >= need_kwh:
        return 0.0
    return round((need_kwh - cover) / hours, 3)


def apply_mehrbedarf_to_safety_fields(
    base_kw: Optional[float],
    deviation_kw: Optional[float],
    mehrbedarf_kw: Optional[float],
    *,
    override_kw: Optional[float] = None,
    coverage_kwh: Optional[float] = None,
    early_purchase_kw: float = 0.0,
    now: Optional[datetime] = None,
) -> Tuple[Optional[float], float, float]:
    """Mehrbedarf senkt nur den Sicherheits-Basiswert und hebt die Abweichung.

    Geteilt durch die Stunden von jetzt bis morgen Mitternacht.
    Eine Übersteuerung gilt exakt in kW.
    Empfohlener Zukauf, BMS und Rest der letzten Tage bleiben außen vor.
    """
    forced = None
    if override_kw is not None and override_kw != "":
        try:
            forced = float(override_kw)
        except (TypeError, ValueError):
            forced = None
        if forced is not None and forced < 0:
            forced = None
    share = round(forced, 3) if forced is not None else round(mehrbedarf_day_share_kw(mehrbedarf_kw, now), 3)
    try:
        early = max(0.0, float(early_purchase_kw or 0.0))
    except (TypeError, ValueError):
        early = 0.0
    dev = 0.0 if deviation_kw is None else float(deviation_kw)
    new_base = None if base_kw is None else round(float(base_kw) - share, 3)
    return new_base, round(dev + share + early, 3), share


def spread_daily_kwh(total: float) -> List[float]:
    """Tagesenergie auf eine Tageslichtkurve legen, wenn keine Stundenwerte da sind."""
    weights = []
    for hour in range(HOURS):
        if 6 <= hour <= 18:
            weights.append(max(0.0, math.sin(math.pi * (hour - 6) / 12.0)))
        else:
            weights.append(0.0)
    scale = sum(weights) or 1.0
    return [round(max(0.0, total) * w / scale, 4) for w in weights]


def hours_from_map(raw: Any, fallback_total: Optional[float] = None) -> Optional[List[float]]:
    if isinstance(raw, dict) and raw:
        out = [0.0] * HOURS
        found = False
        for hour in range(HOURS):
            key = f"h{hour:02d}"
            if key in raw:
                out[hour] = max(0.0, _f(raw.get(key)))
                found = True
        if found and sum(out) > 0:
            return out
    if fallback_total is not None and fallback_total > 0:
        return spread_daily_kwh(fallback_total)
    return None


def grid_kwh_for_day(
    load_hourly: Sequence[float],
    gen_hourly: Sequence[float],
    efficiency: float,
) -> Dict[str, float]:
    """Netz-kWh, damit der Speicher das Tagesdefizit nach Wirkungsgrad deckt.

    Überschuss, der nach dem Ausgleich übrig bleibt, senkt den Zukauf nicht
    unter null. Nur was der Speicher nicht mehr liefern kann, kommt aus dem Netz.
    """
    eff = min(1.0, max(0.5, _f(efficiency, 0.95)))
    surplus = 0.0
    deficit = 0.0
    load_sum = 0.0
    gen_sum = 0.0
    for hour in range(HOURS):
        load = _f(load_hourly[hour] if hour < len(load_hourly) else 0.0)
        gen = _f(gen_hourly[hour] if hour < len(gen_hourly) else 0.0)
        load_sum += load
        gen_sum += gen
        delta = gen - load
        if delta >= 0:
            surplus += delta
        else:
            deficit -= delta
    delivered = min(surplus, deficit / eff) * eff
    grid = max(0.0, deficit - delivered)
    cycle_loss = min(surplus, deficit / eff) * (1.0 - eff)
    return {
        "grid_kwh": round(grid, 4),
        "plain_kwh": round(max(0.0, deficit - surplus), 4),
        "cycle_loss_kwh": round(cycle_loss, 4),
        "surplus_kwh": round(surplus, 4),
        "deficit_kwh": round(deficit, 4),
        "load_kwh": round(load_sum, 4),
        "gen_kwh": round(gen_sum, 4),
    }


def _hourly_or_zero(raw: Any) -> List[float]:
    out = [0.0] * HOURS
    if not isinstance(raw, list):
        return out
    for i, value in enumerate(raw[:HOURS]):
        out[i] = max(0.0, _f(value))
    return out


def _measured_hours(hourly: Sequence[float]) -> int:
    return sum(1 for value in hourly if value > 0.02)


def _without_seed_tail(hourly: Sequence[float]) -> List[float]:
    """Schneidet die angehängte Schätz-Gerade ab.

    Der Schätzstand kopiert das Mittel der bisherigen Stunden in alle späteren
    Stunden. Drei oder mehr gleiche Schlussstunden, die diesem Mittel gleichen,
    sind diese Schätzung und keine Messung.
    """
    out = [float(value or 0) for value in hourly]
    if len(out) < 4:
        return out
    last = out[-1]
    if last <= 0.01:
        return out
    count = 1
    while count < len(out) and abs(out[-1 - count] - last) <= 0.0002:
        count += 1
    if count < 3:
        return out
    prior = [value for value in out[:-count] if value > 0.01]
    if not prior:
        return out
    average = sum(prior) / len(prior)
    if abs(average - last) > max(0.02, abs(average) * 0.02):
        return out
    for index in range(len(out) - count, len(out)):
        out[index] = 0.0
    return out


def _archived_day_record(base_dir: str, day: str) -> Optional[Dict[str, Any]]:
    """Tagesdatei, falls die Rohmessung noch liegt."""
    path = Path(base_dir) / "energy_monitor" / "energy_timeseries_days" / f"{day}.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    samples = raw.get("samples") if isinstance(raw, dict) else None
    if not isinstance(samples, list) or len(samples) < 2:
        return None
    from control_algorithm.consumption_history import build_day_record

    return build_day_record(day, samples)


def _clamp_step(prev: Optional[float], raw: float, rel: float, abs_kw: float) -> float:
    if prev is None or prev < 0.05:
        return round(max(0.0, raw), 3)
    limit = max(abs_kw, abs(prev) * rel)
    delta = raw - prev
    if delta > limit:
        delta = limit
    elif delta < -limit:
        delta = -limit
    return round(max(0.0, prev + delta), 3)


def _slope_kwh_per_week(values: Sequence[float]) -> Optional[float]:
    n = len(values)
    if n < 4:
        return None
    x_mean = (n - 1) / 2.0
    y_mean = sum(values) / n
    num = 0.0
    den = 0.0
    for i, y in enumerate(values):
        dx = i - x_mean
        num += dx * (y - y_mean)
        den += dx * dx
    if den <= 0:
        return 0.0
    return (num / den) * 7.0


def _trend_label(per_week: Optional[float]) -> str:
    if per_week is None:
        return "zu wenig Tage"
    if per_week > 1.5:
        return "steigend"
    if per_week < -1.5:
        return "fallend"
    return "stabil"


def _mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / len(values)


def apply_recommendation_locks(
    prev: Dict[str, Any],
    raw_kw: Optional[float],
    today: date,
    *,
    season_shift: bool,
    fingerprint: str,
) -> Dict[str, Any]:
    """Wochenwert folgt sofort dem Rohwert aus dem 7-Tage-Schnitt.

    Kein kW-Deckel und keine Sperre auf eine Änderung je Kalenderwoche.
    Der Tageswert bleibt einmal je Kalendertag, höchstens alle 10 Stunden,
    und bewegt sich nur in kleinen Schritten. Eine neue Miner-Annahme setzt
    den Tageswert sofort auf den Rohwert.
    """
    week_id = _iso_week_id(today)
    daily_id = today.isoformat()
    prev_fp = str(prev.get("fingerprint") or "")
    assumption_changed = bool(prev_fp) and prev_fp != fingerprint

    def _opt(key: str) -> Optional[float]:
        raw = prev.get(key)
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    weekly_prev = _opt("weekly_kw")
    daily_prev = _opt("daily_kw")

    if raw_kw is None:
        return {
            "weekly_kw": weekly_prev,
            "daily_kw": daily_prev,
            "raw_kw": None,
            "week_id": week_id,
            "daily_id": prev.get("daily_id"),
            "fingerprint": fingerprint,
            "season_shift": season_shift,
            "weekly_updated": False,
            "daily_updated": False,
        }

    raw_kw = max(0.0, raw_kw)
    weekly = round(raw_kw, 3)
    weekly_updated = weekly_prev is None or abs(weekly - weekly_prev) >= 0.0005

    now = datetime.now()
    refreshed_at = _parsed_stamp(prev.get("daily_updated_at"))
    daily_due = (
        assumption_changed
        or daily_prev is None
        or prev.get("daily_id") != daily_id
        or (refreshed_at is not None and now - refreshed_at >= DAILY_REFRESH)
    )
    if not daily_due:
        daily = round(daily_prev, 3)
        daily_updated = False
        daily_updated_at = prev.get("daily_updated_at")
    elif assumption_changed or daily_prev is None:
        daily = round(raw_kw, 3)
        daily_updated = True
        daily_updated_at = now.isoformat(timespec="seconds")
    else:
        daily = _clamp_step(daily_prev, raw_kw, DAILY_STEP_REL, DAILY_STEP_ABS)
        daily_updated = True
        daily_updated_at = now.isoformat(timespec="seconds")

    return {
        "weekly_kw": weekly,
        "daily_kw": daily,
        "raw_kw": round(raw_kw, 3),
        "week_id": week_id,
        "daily_id": daily_id,
        "fingerprint": fingerprint,
        "season_shift": season_shift,
        "weekly_updated": weekly_updated,
        "daily_updated": daily_updated,
        "daily_updated_at": daily_updated_at,
        "updated_at": now.isoformat(timespec="seconds"),
    }


def _parsed_stamp(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None


def _avg_base(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not rows:
        return {"days": 0, "base_kwh": None, "base_kw": None, "peak_kwh": None, "peak_date": None}
    base_mean = sum(r["base_kwh"] for r in rows) / len(rows)
    peak = max(rows, key=lambda row: row["base_kwh"])
    peak_date = peak.get("date")
    if hasattr(peak_date, "isoformat"):
        peak_date = peak_date.isoformat()
    return {
        "days": len(rows),
        "base_kwh": round(base_mean, 2),
        "base_kw": round(base_mean / HOURS, 3),
        "peak_kwh": round(float(peak["base_kwh"]), 2),
        "peak_date": None if peak_date is None else str(peak_date)[:10],
    }


def build_report_from_parts(
    days: List[Dict[str, Any]],
    miners: List[Dict[str, Any]],
    modes: Dict[str, str],
    *,
    efficiency: float,
    today: date,
    prev: Optional[Dict[str, Any]] = None,
    algo_enabled: bool = False,
    weather_bump_kw: float = 0.0,
    soc_hold_kw: float = 0.0,
    weather_meta: Optional[Dict[str, Any]] = None,
    targets: Optional[Dict[str, Any]] = None,
    soc_live: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Rechnet den Bericht aus vorbereiteten Tagen. Schaltet nichts."""
    prev = dict(prev or {})
    eff = min(1.0, max(0.5, _f(efficiency, 0.95)))
    weather_meta = dict(weather_meta or {})
    targets = dict(targets or default_targets())
    soc_live = dict(soc_live or {})
    miner_out: List[Dict[str, Any]] = []
    normalized_modes: Dict[str, str] = {}
    continuous_kw = 0.0
    for miner in miners:
        ip = str(miner.get("ip") or "")
        if not ip:
            continue
        mode = modes.get(ip) or "off"
        if mode not in MODES:
            mode = "off"
        normalized_modes[ip] = mode
        power = max(0.0, _f(miner.get("power_kw")))
        if mode == "continuous":
            continuous_kw += power
        miner_out.append(
            {
                "ip": ip,
                "name": miner.get("name") or ip,
                "power_kw": round(power, 2),
                "mode": mode,
                "algo_enabled": bool(miner.get("algo_enabled")),
            }
        )
    fingerprint = "|".join(
        f"{m['ip']}:{m['mode']}:{m['power_kw']:.2f}" for m in miner_out
    )

    rated: List[Dict[str, Any]] = []
    series: List[Dict[str, Any]] = []
    base_days: List[Dict[str, Any]] = []
    chart_days: List[Dict[str, Any]] = []
    skipped_incomplete = 0
    partial_shown = 0
    hydro_positive = 0

    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        base_hourly = _hourly_or_zero(day.get("base_hourly"))
        base_kwh = round(sum(base_hourly), 4)
        measured = _measured_hours(base_hourly)
        is_today = day_date == today
        complete = (not is_today) and measured >= MIN_HOURS and base_kwh > 0
        chart_hourly = base_hourly
        chart_kwh = base_kwh
        if day.get("seeded") and not complete and not is_today:
            chart_hourly = _without_seed_tail(base_hourly)
            chart_kwh = round(sum(chart_hourly), 4)
        partial = (not is_today) and (not complete) and chart_kwh > 0
        if partial:
            partial_shown += 1
        elif (not is_today) and base_kwh > 0 and not complete:
            skipped_incomplete += 1
        hydro_hourly = _hourly_or_zero(day.get("hydro_hourly"))
        hydro_kwh = round(sum(hydro_hourly), 4)
        if hydro_kwh > 0.05:
            hydro_positive += 1
        pv_raw = day.get("pv_hourly")
        pv_known = isinstance(pv_raw, list) and len(pv_raw) >= HOURS
        pv_hourly = _hourly_or_zero(pv_raw) if pv_known else None
        pv_kwh = round(sum(pv_hourly), 4) if pv_hourly is not None else None

        if complete:
            entry = {
                "date": day_date,
                "base_kwh": base_kwh,
                "base_hourly": base_hourly,
                "pv_kwh": pv_kwh,
            }
            base_days.append(entry)
            chart_days.append(entry)
        elif partial:
            chart_days.append(
                {
                    "date": day_date,
                    "base_kwh": chart_kwh,
                    "base_hourly": chart_hourly,
                    "pv_kwh": pv_kwh,
                    "partial": True,
                }
            )
        row: Dict[str, Any] = {
            "date": day_date.isoformat(),
            "base_kwh": (chart_kwh if partial else base_kwh) if not is_today else None,
            "pv_kwh": pv_kwh,
            "pv_predicted_kwh": day.get("pv_predicted_kwh"),
            "hydro_kwh": hydro_kwh if (complete or is_today) else None,
            "gap_kwh": None,
            "used": False,
        }
        if complete and pv_hourly is not None:
            gen_hourly = [pv_hourly[h] + hydro_hourly[h] for h in range(HOURS)]
            load_hourly = [base_hourly[h] + continuous_kw for h in range(HOURS)]
            bal = grid_kwh_for_day(load_hourly, gen_hourly, eff)
            row["used"] = True
            row["gap_kwh"] = round(bal["load_kwh"] - bal["gen_kwh"], 2)
            row["base_kwh"] = base_kwh
            rated.append(
                {
                    "date": day_date,
                    "base_kwh": base_kwh,
                    "pv_kwh": pv_kwh or 0.0,
                    "hydro_kwh": hydro_kwh,
                    "grid_kwh": bal["grid_kwh"],
                    "cycle_loss_kwh": bal["cycle_loss_kwh"],
                }
            )
        if 0 <= (today - day_date).days <= LOOKBACK_CHART:
            series.append(row)

    rated.sort(key=lambda r: r["date"])
    base_days.sort(key=lambda r: r["date"])
    chart_days.sort(key=lambda r: r["date"])
    series.sort(key=lambda r: r["date"])
    rate_days = rated[-LOOKBACK_RATE:]
    raw_kw = None
    if rate_days:
        raw_kw = sum(r["grid_kwh"] for r in rate_days) / (len(rate_days) * HOURS)
    base_raw_kw = raw_kw
    weather_bump = max(0.0, _f(weather_bump_kw))
    soc_extra = max(0.0, _f(soc_hold_kw))
    if raw_kw is not None:
        raw_kw = max(0.0, raw_kw + weather_bump + soc_extra)

    recent_base = [r["base_kwh"] for r in base_days[-7:]]
    older_base = [r["base_kwh"] for r in base_days[-14:-7]]
    season_shift = False
    if len(recent_base) >= 4 and len(older_base) >= 4:
        recent_mean = sum(recent_base) / len(recent_base)
        older_mean = sum(older_base) / len(older_base)
        if older_mean > 1 and recent_mean > older_mean * 1.20:
            season_shift = True
    recent_pv = rated[-7:]
    older_pv = rated[-14:-7]
    if len(recent_pv) >= MIN_PV_DAYS and len(older_pv) >= MIN_PV_DAYS:
        recent_sum = sum(r["pv_kwh"] for r in recent_pv)
        older_sum = sum(r["pv_kwh"] for r in older_pv)
        if older_sum > 1 and recent_sum < older_sum * 0.70:
            season_shift = True

    trend = _slope_kwh_per_week([r["base_kwh"] for r in base_days[-28:]])
    locks = apply_recommendation_locks(
        prev,
        raw_kw,
        today,
        season_shift=season_shift,
        fingerprint=fingerprint,
    )

    profile_days = base_days[-7:]
    history_avg = [0.0] * HOURS
    if profile_days:
        for hour in range(HOURS):
            history_avg[hour] = round(
                sum(r["base_hourly"][hour] for r in profile_days) / len(profile_days),
                3,
            )
    today_hourly: List[Optional[float]] = [None] * HOURS
    today_block: Dict[str, Any] = {
        "base_kwh": None,
        "base_kw": None,
        "hours": None,
        "extrapolated_kwh": None,
        "pv_kwh": None,
    }
    for day in days:
        if str(day.get("date") or "")[:10] != today.isoformat():
            continue
        raw_today = day.get("today_hourly_actual")
        if isinstance(raw_today, list):
            for hour, value in enumerate(raw_today[:HOURS]):
                today_hourly[hour] = None if value is None else round(_f(value), 3)
        hours = _f(day.get("hours_elapsed"))
        so_far = _f(day.get("base_so_far_kwh"))
        if hours > 0.2:
            today_block = {
                "base_kwh": round(so_far, 2),
                "base_kw": round(so_far / hours, 3),
                "hours": round(hours, 2),
                "extrapolated_kwh": round(so_far / hours * HOURS, 2),
                "pv_kwh": (
                    round(_f(day.get("pv_so_far_kwh")), 2)
                    if day.get("pv_so_far_kwh") is not None
                    else None
                ),
            }
        break

    avg_loss = _mean([r["cycle_loss_kwh"] for r in rate_days])
    avg_grid = _mean([r["grid_kwh"] for r in rate_days])
    avg_pv = _mean([r["pv_kwh"] for r in rate_days])
    avg_base = _mean([r["base_kwh"] for r in rate_days])
    avg_hydro = _mean([r["hydro_kwh"] for r in rate_days])
    weekly = locks.get("weekly_kw")

    alerts: List[str] = []
    notices: List[str] = [
        "Diese Seite schaltet keine Miner und ändert keine Steuerung. Die Auswahl ist nur die Annahme für die Rechnung.",
        "Der laufende Tag geht nicht in den Zukauf. Die PV bis zum Abend linear hochzurechnen würde den Wert verfälschen.",
    ]
    if weather_meta.get("ok") and weather_bump > 0.005:
        notices.append(
            f"Wetterprognose des Steuerungsalgorithmus ({WEATHER_FORECAST_DAYS} Tage): schlechteres Ende der Woche → "
            f"Zukauf leicht um {weather_bump:.2f} kW angehoben."
        )
    elif weather_meta.get("ok"):
        notices.append(
            f"Wetterprognose des Steuerungsalgorithmus ({WEATHER_FORECAST_DAYS} Tage). Keine Anhebung nötig."
        )
    elif weather_meta.get("error"):
        notices.append(f"Wettervorhersage nicht verfügbar: {weather_meta.get('error')}")
    if targets.get("soc_hold_enabled") and soc_extra > 0.005:
        notices.append(
            f"Speicherziel {targets.get('soc_hold_percent')} % über "
            f"{int(targets.get('soc_hold_horizon_hours') or 24)} h → +{soc_extra:.2f} kW in der Empfehlung."
        )
    elif targets.get("soc_hold_enabled"):
        notices.append(
            f"Speicherziel {targets.get('soc_hold_percent')} % aktiv "
            f"({int(targets.get('soc_hold_horizon_hours') or 24)} h). Aktuell kein Mehrzukauf nötig."
        )
    if len(rate_days) < MIN_PV_DAYS:
        alerts.append(
            f"Erst {len(rate_days)} Tag(e) mit PV und vollständigem Grundverbrauch. "
            "Der Zukauf ist deshalb noch unsicher und wird nicht mit einem Monatsmittel aufgefüllt."
        )
    elif len(rate_days) < 7:
        alerts.append(
            f"PV liegt nur für {len(rate_days)} Tage vor. Der Zukauf nutzt genau diese Tage, ohne Monats-Schätzung."
        )
    if hydro_positive == 0:
        notices.append(
            "Wasserkraft steht in den gespeicherten Tagen auf 0 kWh und wird nicht geschätzt."
        )
    if partial_shown:
        notices.append(
            f"{partial_shown} Tage sind nur teilweise gemessen. Die Jahreskurve zeigt diese kWh, der Zukauf lässt sie aus."
        )
    if skipped_incomplete:
        notices.append(
            f"{skipped_incomplete} unvollständige Tage (unter {MIN_HOURS} Stunden Grundverbrauch) zählen nicht mit."
        )
    if avg_loss is not None:
        notices.append(
            f"Akku-Wirkungsgrad {eff:.0%}: zwischengespeicherte Energie verursacht im Schnitt "
            f"{avg_loss:.2f} kWh Verlust pro Tag. Genug Überschuss trägt den, dann bleibt der Zukauf 0."
        )
    notices.append(
        "Einspeisung bei vollem Speicher ist nicht als Extra-Zukauf eingerechnet. "
        "Dafür gibt es keine verlässliche Tagesreihe."
    )
    if continuous_kw <= 0:
        notices.append(
            "Kein Miner ist als durchgehend markiert. Historische Miner-Laufzeit steckt nicht im Grundverbrauch."
        )
    else:
        names = [
            f"{m['name']} ({m['power_kw']:.1f} kW)"
            for m in miner_out
            if m["mode"] == "continuous"
        ]
        notices.append(
            "Durchgehend gerechnet, mit der kW-Zahl aus dem Steuerungsalgorithmus: "
            + ", ".join(names)
            + "."
        )
    for miner in miner_out:
        if miner["mode"] != "off":
            continue
        if algo_enabled and miner["algo_enabled"]:
            alerts.append(
                f"{miner['name']} ist in dieser Rechnung aus. Der Steuerungsalgorithmus kann ihn bei schönem Wetter trotzdem einschalten. "
                "Diese Seite schaltet ihn nicht ab. Die Empfehlung gilt nur unter der Annahme, dass er nicht läuft."
            )
        else:
            notices.append(f"{miner['name']} ist in dieser Rechnung aus und zählt nicht zum Zukauf.")
    if weekly == 0:
        alerts.append(
            "Rest der letzten Tage ist 0 kW: die gemessene Erzeugung deckt Grundverbrauch und angenommene Dauerläufer inklusive Akkuverlust."
        )

    return {
        "info_only": True,
        "controls_devices": False,
        "weekly_kw": weekly,
        "daily_kw": locks.get("daily_kw"),
        "raw_kw": locks.get("raw_kw"),
        "base_raw_kw": round(base_raw_kw, 3) if base_raw_kw is not None else None,
        "weather_bump_kw": round(weather_bump, 3),
        "soc_hold_kw": round(soc_extra, 3),
        "weekly_kwh_per_day": round(weekly * HOURS, 1) if weekly is not None else None,
        "month_projected_kwh": round(weekly * HOURS * 30, 0) if weekly is not None else None,
        "week_id": locks.get("week_id"),
        "next_week_change": _next_week_date(today),
        "days_used": len(rate_days),
        "uncertain": len(rate_days) < 7,
        "season_shift": season_shift,
        "trend_base_kwh_per_week": round(trend, 2) if trend is not None else None,
        "trend_label": _trend_label(trend),
        "battery_efficiency": eff,
        "continuous_kw": round(continuous_kw, 2),
        "targets": targets,
        "weather": weather_meta,
        "soc_live": soc_live,
        "window": {
            "base_kwh": round(avg_base, 2) if avg_base is not None else None,
            "pv_kwh": round(avg_pv, 2) if avg_pv is not None else None,
            "hydro_kwh": round(avg_hydro, 2) if avg_hydro is not None else None,
            "grid_kwh": round(avg_grid, 2) if avg_grid is not None else None,
            "cycle_loss_kwh": round(avg_loss, 2) if avg_loss is not None else None,
            "continuous_kwh": round(continuous_kw * HOURS, 2),
        },
        "averages": {
            "today": today_block,
            "week": _avg_base(base_days[-7:]),
            "month": _avg_base(base_days[-30:]),
        },
        "base_history": _history_rows(chart_days),
        "series": [
            {
                "date": row["date"][5:],
                "iso": row["date"],
                "base_kwh": row["base_kwh"],
                "pv_kwh": row["pv_kwh"],
                "hydro_kwh": row["hydro_kwh"],
                "gap_kwh": row["gap_kwh"],
                "used": row["used"],
            }
            for row in series
        ],
        "hourly": {
            "labels": [f"{h:02d}" for h in range(HOURS)],
            "history_avg": history_avg,
            "today": today_hourly,
        },
        "miners": miner_out,
        "algo_enabled": algo_enabled,
        "alerts": alerts,
        "notices": notices,
        "formula": (
            "Zukauf = was der Speicher nach PV, Wasser und Akku-Wirkungsgrad vom Grundverbrauch "
            "plus durchgehende Miner nicht mehr decken kann, gemittelt über die letzten Tage mit PV-Messung."
        ),
        "_locks": locks,
        "_modes": normalized_modes,
    }


def _history_rows(base_days: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for row in base_days:
        item: Dict[str, Any] = {
            "date": row["date"].isoformat() if hasattr(row["date"], "isoformat") else str(row["date"])[:10],
            "base_kwh": round(_f(row.get("base_kwh")), 2),
        }
        if row.get("pv_kwh") is not None:
            item["pv_kwh"] = round(_f(row.get("pv_kwh")), 2)
        if row.get("partial"):
            item["partial"] = True
        rows.append(item)
    return rows


def merge_base_archive(
    previous: Sequence[Dict[str, Any]],
    fresh: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Behält Tages-Grundverbrauch auch dann, wenn die Verbrauchshistorie ältere Tage löscht."""
    by_date: Dict[str, Dict[str, Any]] = {}
    for row in list(previous or []) + list(fresh or []):
        day = str(row.get("date") or "")[:10]
        if not day:
            continue
        slot = dict(by_date.get(day) or {"date": day})
        if row.get("base_kwh") is not None:
            slot["base_kwh"] = round(_f(row.get("base_kwh")), 2)
        if row.get("pv_kwh") is not None:
            slot["pv_kwh"] = round(_f(row.get("pv_kwh")), 2)
        if "partial" in row:
            slot["partial"] = bool(row.get("partial"))
        by_date[day] = slot
    out: List[Dict[str, Any]] = []
    for day in sorted(by_date)[-BASE_ARCHIVE_DAYS:]:
        slot = by_date[day]
        if slot.get("base_kwh") is None:
            continue
        item = {"date": day, "base_kwh": slot["base_kwh"]}
        if slot.get("pv_kwh") is not None:
            item["pv_kwh"] = slot["pv_kwh"]
        if slot.get("partial"):
            item["partial"] = True
        out.append(item)
    return out


def _calendar_slots(
    by_date: Dict[str, Dict[str, Any]],
    start: date,
    end: date,
) -> List[Dict[str, Any]]:
    slots: List[Dict[str, Any]] = []
    day = start
    while day <= end:
        iso = day.isoformat()
        src = by_date.get(iso)
        slot = {
            "date": iso,
            "base_kwh": None if src is None else src["base_kwh"],
            "pv_kwh": None if src is None else src.get("pv_kwh"),
        }
        if src is not None and src.get("partial"):
            slot["partial"] = True
        slots.append(slot)
        day += timedelta(days=1)
    return slots


def year_curve_slots(rows: Sequence[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Fenster der Jahreskurve: erster gemessener Tag bis gestern, höchstens 365 Tage.

    Jeder Kalendertag in diesem Fenster ist ein Punkt, kurze Lücken dazwischen
    bleiben leer. Tage vor der ersten Messung fehlen, damit die Kurve die
    Breite füllt und jeden Tag um einen Punkt wächst. Ab 365 Kalender- oder
    Messtagen bleiben die letzten 365 Tage stehen.
    """
    by_date = {row["date"]: row for row in merge_base_archive([], rows)}
    end = today - timedelta(days=1)
    measured = [
        date.fromisoformat(day)
        for day, row in by_date.items()
        if row.get("base_kwh") is not None and day <= end.isoformat()
    ]
    if not measured:
        return []
    first = min(measured)
    span = (end - first).days + 1
    if span >= YEAR_DAYS or len(measured) >= YEAR_DAYS:
        start = end - timedelta(days=YEAR_DAYS - 1)
        if start < first:
            start = first
    else:
        start = first
    return _calendar_slots(by_date, start, end)


def describe_history(rows: Sequence[Dict[str, Any]], today: date) -> Dict[str, Any]:
    """Kennzahlen über 365 Tage bis gestern. Die Jahreskurve nutzt das gewachsene Fenster."""
    by_date = {row["date"]: row for row in merge_base_archive([], rows)}
    end = today - timedelta(days=1)
    start = end - timedelta(days=YEAR_DAYS - 1)
    slots = _calendar_slots(by_date, start, end)
    measured = [slot for slot in slots if slot["base_kwh"] is not None]
    full_days = [slot for slot in measured if not slot.get("partial")]
    ranked = full_days or measured
    hungriest = max(ranked, key=lambda slot: slot["base_kwh"]) if ranked else None
    quietest = min(ranked, key=lambda slot: slot["base_kwh"]) if ranked else None
    weeks: Dict[str, List[float]] = {}
    for slot in ranked:
        stamp = date.fromisoformat(slot["date"])
        iso = stamp.isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}"
        weeks.setdefault(key, []).append(slot["base_kwh"])
    week_rows = [
        {
            "week": key,
            "label": "KW " + key.split("-W")[-1],
            "base_kwh": round(sum(values) / len(values), 2),
            "days": len(values),
        }
        for key, values in sorted(weeks.items())
    ][-12:]
    sun_rows = [slot for slot in ranked if slot.get("pv_kwh")]
    sun = None
    if sun_rows:
        base_mean = sum(slot["base_kwh"] for slot in sun_rows) / len(sun_rows)
        pv_mean = sum(slot["pv_kwh"] for slot in sun_rows) / len(sun_rows)
        covered = sum(1 for slot in sun_rows if slot["pv_kwh"] >= slot["base_kwh"])
        sun = {
            "days": len(sun_rows),
            "covered_days": covered,
            "base_kwh": round(base_mean, 2),
            "pv_kwh": round(pv_mean, 2),
            "cover": round(pv_mean / base_mean, 2) if base_mean > 0 else None,
        }
    year = year_curve_slots(rows, today)
    return {
        "year": year,
        "filled_days": len(measured),
        "year_days": len(year),
        "from": year[0]["date"] if year else None,
        "to": year[-1]["date"] if year else None,
        "weeks": week_rows,
        "highlights": {
            "hungriest": (
                {"date": hungriest["date"], "base_kwh": hungriest["base_kwh"]}
                if hungriest
                else None
            ),
            "quietest": (
                {"date": quietest["date"], "base_kwh": quietest["base_kwh"]}
                if quietest
                else None
            ),
        },
        "sun": sun,
    }


def _yield_maps(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for row in state.get("yield_history") or []:
        day = str(row.get("date") or "")[:10]
        if not day or row.get("excluded"):
            continue
        if row.get("actual") is None:
            continue
        out[day] = row
    return out


def _efficiency(state: Dict[str, Any]) -> float:
    try:
        from control_algorithm.soc_calibration import normalize_battery_efficiency

        return normalize_battery_efficiency(state.get("battery_efficiency"))
    except Exception:
        return min(1.0, max(0.5, _f(state.get("battery_efficiency"), 0.95) or 0.95))


def _miner_inputs(base_dir: str) -> Tuple[List[Dict[str, Any]], bool]:
    from control_algorithm.config import load_config, load_miners, merge_devices_from_miners

    cfg = load_config()
    miners = []
    for dev in merge_devices_from_miners(cfg, load_miners()):
        if dev.get("type") != "miner":
            continue
        miners.append(
            {
                "ip": dev.get("ip"),
                "name": dev.get("note") or dev.get("ip"),
                "power_kw": dev.get("power_kw") or 0,
                "algo_enabled": bool(dev.get("enabled")),
            }
        )
    return miners, bool(cfg.get("enabled"))


def _today_actual(base_dir: str, today: date) -> Dict[str, Any]:
    from control_algorithm.consumption_history import (
        integrate_base_miner_kwh_by_hour,
        integrate_kw_by_hour,
    )
    from energy_timeseries_24h import load_timeseries_state

    empty = {
        "date": today.isoformat(),
        "base_hourly": [0.0] * HOURS,
        "hydro_hourly": [0.0] * HOURS,
        "pv_hourly": None,
        "base_so_far_kwh": 0.0,
        "pv_so_far_kwh": None,
        "hours_elapsed": 0.0,
        "today_hourly_actual": [None] * HOURS,
    }
    try:
        ts = load_timeseries_state(base_dir)
    except Exception:
        return empty
    if str(ts.get("date") or "")[:10] != today.isoformat():
        return empty
    samples = list(ts.get("samples") or [])
    if len(samples) < 2:
        return empty
    _total, _miner, base = integrate_base_miner_kwh_by_hour(samples)
    generation = integrate_kw_by_hour(samples, "erzeugung")
    last_m = max(_f(s.get("m")) for s in samples)
    hour_now = int(last_m // 60)
    actual: List[Optional[float]] = [None] * HOURS
    for hour in range(min(HOURS, hour_now + 1)):
        actual[hour] = round(base[hour], 4)
    return {
        "date": today.isoformat(),
        "base_hourly": [0.0] * HOURS,
        "hydro_hourly": [0.0] * HOURS,
        "pv_hourly": None,
        "base_so_far_kwh": round(sum(base[: hour_now + 1]), 4),
        "pv_so_far_kwh": round(sum(generation[: hour_now + 1]), 4),
        "hours_elapsed": round(max(last_m, 1.0) / 60.0, 3),
        "today_hourly_actual": actual,
    }


def load_days(base_dir: str, today: Optional[date] = None) -> Tuple[List[Dict[str, Any]], float]:
    from control_algorithm.config import load_state
    from control_algorithm.consumption_history import load_history

    today = today or date.today()
    state = load_state()
    yields = _yield_maps(state)
    history = load_history(base_dir)
    days: List[Dict[str, Any]] = []
    for row in history.get("days") or []:
        day = str(row.get("date") or "")[:10]
        if not day or day >= today.isoformat():
            continue
        pv_hourly = None
        if day in yields:
            pv_hourly = hours_from_map(
                yields[day].get("actual_hours"),
                _f(yields[day].get("actual")),
            )
        base_hourly = _hourly_or_zero(row.get("hourly_base_kwh"))
        hydro_hourly = _hourly_or_zero(row.get("hourly_hydro_kwh"))
        seeded = bool(row.get("seeded"))
        archived = _archived_day_record(base_dir, day)
        if archived is not None:
            archived_base = _hourly_or_zero(archived.get("hourly_base_kwh"))
            if seeded or _measured_hours(archived_base) > _measured_hours(base_hourly):
                base_hourly = archived_base
                hydro_hourly = _hourly_or_zero(archived.get("hourly_hydro_kwh"))
                seeded = False
        remembered = yields.get(day) if isinstance(yields.get(day), dict) else {}
        days.append(
            {
                "date": day,
                "base_hourly": base_hourly,
                "hydro_hourly": hydro_hourly,
                "pv_hourly": pv_hourly,
                "pv_predicted_kwh": remembered.get("predicted"),
                "seeded": seeded,
            }
        )
    days.append(_today_actual(base_dir, today))
    return days, _efficiency(state)


def weather_worsening_score(days: Sequence[Dict[str, Any]]) -> float:
    """0 = gleich/besser, 1 = stark schlechter werdend über die Woche."""
    early = [d["sun_factor"] for d in days[:3] if d.get("sun_factor") is not None]
    late = [d["sun_factor"] for d in days[4:7] if d.get("sun_factor") is not None]
    if len(early) < 2 or len(late) < 2:
        return 0.0
    early_m = sum(early) / len(early)
    late_m = sum(late) / len(late)
    if early_m <= 0.05:
        return 0.0
    drop = (early_m - late_m) / early_m
    return round(max(0.0, min(1.0, drop)), 3)


def weather_bump_from_score(base_kw: Optional[float], score: float, enabled: bool) -> float:
    if not enabled or base_kw is None or score <= 0.02:
        return 0.0
    bump = float(base_kw) * WEATHER_BUMP_FRAC * float(score)
    return round(max(0.0, bump), 3)


def algorithm_weather_outlook(
    today: date,
    algo: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """7-Tage-PV aus der Prognose des Steuerungsalgorithmus. Kein eigener Wetterabruf."""
    if algo is None:
        try:
            from control_algorithm.config import load_state

            algo = load_state()
        except Exception:
            algo = {}
    if not isinstance(algo, dict):
        algo = {}
    by_date = algo.get("pv_forecast_by_date")
    if not isinstance(by_date, dict):
        by_date = {}
    days: List[Dict[str, Any]] = []
    for offset in range(WEATHER_FORECAST_DAYS):
        day = (today + timedelta(days=offset)).isoformat()
        row = by_date.get(day)
        kwh = None
        if isinstance(row, dict) and row.get("daily_kwh") is not None:
            try:
                kwh = float(row["daily_kwh"])
            except (TypeError, ValueError):
                kwh = None
        days.append(
            {
                "date": day,
                "offset": offset,
                "pv_kwh": None if kwh is None else round(kwh, 3),
                "sun_factor": None if kwh is None else round(kwh, 3),
                "samples": 0 if kwh is None else 1,
            }
        )
    score = weather_worsening_score(days)
    ok = any(day.get("pv_kwh") is not None for day in days)
    fetched = algo.get("last_weather_fetch")
    meta = {
        "ok": ok,
        "source": "steuerungsalgorithmus",
        "forecast_days": WEATHER_FORECAST_DAYS,
        "cached": False,
        "days": days,
        "worsening_score": score,
        "fetched_at": fetched,
        "error": None if ok else "Keine PV-Prognose im Steuerungsalgorithmus.",
    }
    cache = {
        "ok": ok,
        "source": "steuerungsalgorithmus",
        "anchor_date": today.isoformat(),
        "days": days,
        "worsening_score": score,
        "fetched_at_iso": fetched,
    }
    return meta, cache


def fetch_week_weather(
    state: Dict[str, Any],
    today: date,
    *,
    force: bool = False,
    algo: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Liest die PV-Prognose des Steuerungsalgorithmus. Kein eigener Open-Meteo-Abruf."""
    del state, force
    return algorithm_weather_outlook(today, algo)


def _storage_kwh() -> Optional[float]:
    try:
        from control_algorithm.config import load_config

        val = load_config().get("storage_kwh")
        if val is None:
            return None
        return max(1.0, float(val))
    except Exception:
        return None


def _live_soc_percent() -> Optional[float]:
    try:
        from control_algorithm.live_data import load_live_snapshot

        raw = load_live_snapshot().get("soc_percent")
        if raw is None:
            return None
        return max(0.0, min(100.0, float(str(raw).replace("%", "").replace(",", "."))))
    except Exception:
        return None


def soc_hold_extra_kw(
    targets: Dict[str, Any],
    *,
    efficiency: float,
    current_soc: Optional[float],
    storage_kwh: Optional[float],
) -> Tuple[float, Dict[str, Any]]:
    """Dauer-kW, um den Ziel-SoC im gewählten Fenster zu erreichen/halten."""
    info: Dict[str, Any] = {
        "enabled": bool(targets.get("soc_hold_enabled")),
        "target_percent": targets.get("soc_hold_percent"),
        "horizon_hours": int(targets.get("soc_hold_horizon_hours") or 24),
        "current_soc": current_soc,
        "storage_kwh": storage_kwh,
        "gap_percent": None,
        "needed_kwh": None,
        "extra_kw": 0.0,
    }
    if not info["enabled"]:
        return 0.0, info
    if current_soc is None or storage_kwh is None:
        info["note"] = "SoC oder Speicherkapazität fehlt."
        return 0.0, info
    target = float(targets.get("soc_hold_percent") or 5.0)
    horizon = 48 if int(targets.get("soc_hold_horizon_hours") or 24) >= 48 else 24
    gap = max(0.0, target - float(current_soc))
    info["gap_percent"] = round(gap, 2)
    if gap <= 0.05:
        info["note"] = "Ziel bereits erreicht oder überschritten."
        return 0.0, info
    eff = min(1.0, max(0.5, float(efficiency)))
    needed = (gap / 100.0) * float(storage_kwh) / eff
    extra = needed / float(horizon)
    info["needed_kwh"] = round(needed, 3)
    info["extra_kw"] = round(extra, 3)
    info["horizon_hours"] = horizon
    return round(extra, 3), info


def _clamp_kw(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _round_step(value: float, step: float) -> float:
    return math.floor((value / step) + 0.5) * step


def _sun_hours(hours: Any) -> Tuple[Optional[int], Optional[int]]:
    first: Optional[int] = None
    last: Optional[int] = None
    if not isinstance(hours, dict):
        return None, None
    for key, val in hours.items():
        try:
            hour = int(str(key).replace("h", ""))
            kwh = float(val or 0)
        except (TypeError, ValueError):
            continue
        if kwh < PURCHASE_PV_HOUR_KWH:
            continue
        if first is None or hour < first:
            first = hour
        if last is None or hour > last:
            last = hour
    return first, last


def _first_sun_hour(hours: Any) -> Optional[int]:
    return _sun_hours(hours)[0]


def in_pv_daylight(now: datetime, today_hours: Any) -> bool:
    """True zwischen der ersten und der letzten heutigen PV-Stunde."""
    first, last = _sun_hours(today_hours)
    if first is None or last is None:
        return False
    return first <= now.hour <= last


def hours_until_morning_sun(now: datetime, today_hours: Any, tomorrow_hours: Any) -> float:
    """Stunden bis zur ersten Stunde mit mindestens 0,1 kWh Sonne. Mindestens 1."""
    today_first = _first_sun_hour(today_hours)
    if today_first is not None and now.hour < today_first:
        target = now.replace(hour=today_first, minute=0, second=0, microsecond=0)
    else:
        morning = _first_sun_hour(tomorrow_hours)
        if morning is None:
            morning = 7
        target = (now + timedelta(days=1)).replace(
            hour=morning, minute=0, second=0, microsecond=0
        )
    return max(1.0, (target - now).total_seconds() / 3600.0)


def purchase_setpoint_kw(
    *,
    soc_percent: Optional[float],
    storage_kwh: Optional[float],
    min_soc_percent: float,
    daily_base_kwh: Optional[float],
    tomorrow_pv_kwh: Optional[float],
    hours_until_sun: float,
    soc_mean_3d: Optional[float] = None,
    target_soc: float = PURCHASE_SOC_TARGET,
) -> Dict[str, Any]:
    """Empfohlener Dauer-Zukauf in kW.

    P_soc gleicht den Speicher langsam auf das Ziel aus (168 h, Totzone,
    begrenzt). P_hist macht dasselbe mit dem Mittel der letzten drei Tage.
    P_fcst setzt die Tageslast gegen die PV von morgen. Der Minsock-Boden
    hebt das Ergebnis, wenn die Nacht sonst unter die Grenze fällt.
    Angezeigt wird das gerundete, auf 0…2 kW geklemmte Ergebnis.
    """
    empty = {
        "kw": None,
        "p_soc": 0.0,
        "p_hist": 0.0,
        "p_fcst": 0.0,
        "p_raw": None,
        "p_floor": 0.0,
        "hours_until_sun": None,
        "daily_base_kwh": None,
    }
    if soc_percent is None or storage_kwh is None or storage_kwh <= 0:
        return empty
    storage = float(storage_kwh)
    horizon = max(1.0, float(hours_until_sun))
    gap = float(target_soc) - float(soc_percent)
    if abs(gap) <= PURCHASE_SOC_DEADBAND:
        p_soc = 0.0
    else:
        p_soc = _clamp_kw(gap / 100.0 * storage / PURCHASE_SOC_HOURS, -PURCHASE_SOC_LIMIT, PURCHASE_SOC_LIMIT)
    if soc_mean_3d is None:
        p_hist = 0.0
    else:
        hist_gap = float(target_soc) - float(soc_mean_3d)
        p_hist = _clamp_kw(
            hist_gap / 100.0 * storage / PURCHASE_HIST_HOURS,
            -PURCHASE_HIST_LIMIT,
            PURCHASE_HIST_LIMIT,
        )
    daily = None if daily_base_kwh is None else max(0.0, float(daily_base_kwh))
    if daily is None or tomorrow_pv_kwh is None:
        p_fcst = 0.0
    else:
        p_fcst = _clamp_kw(
            (daily - float(tomorrow_pv_kwh)) / HOURS,
            PURCHASE_FCST_MIN,
            PURCHASE_FCST_MAX,
        )
    p_raw = p_soc + p_hist + p_fcst
    p_floor = 0.0
    if daily is not None:
        e_load = (daily / HOURS) * horizon
        e_above = (float(soc_percent) - float(min_soc_percent)) / 100.0 * storage
        buffer_kwh = PURCHASE_SOC_DEADBAND / 100.0 * storage
        e_floor = max(0.0, e_load + buffer_kwh - e_above)
        if e_floor >= PURCHASE_FLOOR_SKIP_KWH:
            p_floor = e_floor / (PURCHASE_FLOOR_EFF * horizon)
    held = _clamp_kw(max(p_raw, p_floor), 0.0, PURCHASE_MAX_KW)
    shown = round(_round_step(held, PURCHASE_STEP_KW), 2)
    return {
        "kw": shown,
        "p_soc": round(p_soc, 3),
        "p_hist": round(p_hist, 3),
        "p_fcst": round(p_fcst, 3),
        "p_raw": round(p_raw, 3),
        "p_floor": round(p_floor, 3),
        "hours_until_sun": round(horizon, 2),
        "daily_base_kwh": round(daily, 2) if daily is not None else None,
    }


def _recent_daily_base_kwh(algo_state: Dict[str, Any], days: Sequence[Dict[str, Any]], today: date) -> Optional[float]:
    bases: List[float] = []
    for row in ((algo_state.get("energy_week_plan") or {}).get("days") or [])[:3]:
        try:
            value = float((row.get("daily_totals") or {}).get("base_kwh") or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            bases.append(value)
    if bases:
        return sum(bases) / len(bases)
    totals: List[float] = []
    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date >= today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        total = sum(hourly)
        if _measured_hours(hourly) >= MIN_HOURS and total > 0:
            totals.append(total)
    last = totals[-3:]
    if not last:
        return None
    return sum(last) / len(last)


def _complete_base_totals(
    algo_state: Dict[str, Any],
    days: Sequence[Dict[str, Any]],
    today: date,
    lookback: int,
) -> List[float]:
    """Grundverbrauch der letzten vollständigen Tage, neueste zuerst aus dem Wochenplan."""
    bases: List[float] = []
    for row in (algo_state.get("energy_week_plan") or {}).get("days") or []:
        try:
            value = float((row.get("daily_totals") or {}).get("base_kwh") or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            bases.append(value)
        if len(bases) >= lookback:
            break
    if len(bases) >= max(3, lookback // 2):
        return bases[:lookback]
    totals: List[float] = []
    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date >= today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        total = sum(hourly)
        if _measured_hours(hourly) >= MIN_HOURS and total > 0:
            totals.append(total)
    return totals[-lookback:]


def hard_min_soc_percent(raw: Any) -> float:
    """Mindest-SoC aus der Steuerung, Korridor 30–35 %. Keine Planungsbänder."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = MIN_SOC_HARD_HIGH
    return _clamp_kw(value, MIN_SOC_HARD_LOW, MIN_SOC_HARD_HIGH)


PURCHASE_MIN_SOC_MIN = 0.0
PURCHASE_MIN_SOC_MAX = 90.0


def normalize_purchase_min_soc(raw: Any) -> Optional[float]:
    """Eigener Mindest-SoC des Rechners. Leer heißt: Wert der Steuerung nehmen."""
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return max(PURCHASE_MIN_SOC_MIN, min(PURCHASE_MIN_SOC_MAX, value))


def purchase_min_soc_for_calculation(raw: Any, algorithm_min_soc: Any) -> float:
    """Mindest-SoC für den empfohlenen Zukauf.

    Eine gespeicherte Zahl gilt so, wie sie steht, ohne den Korridor 30–35 %.
    Ohne eigene Zahl bleibt der Wert aus dem Steuerungsalgorithmus, dort geklemmt.
    """
    chosen = normalize_purchase_min_soc(raw)
    if chosen is None:
        return hard_min_soc_percent(algorithm_min_soc)
    return chosen


def normalize_rest_soc_setpoint(raw: Any) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = REST_SOC_SETPOINT_DEFAULT
    return max(REST_SOC_SETPOINT_MIN, min(REST_SOC_SETPOINT_MAX, value))


def normalize_rest_bv_risk(raw: Any) -> float:
    try:
        value = float(0.0 if raw is None else raw)
    except (TypeError, ValueError):
        value = 0.0
    return max(0.0, min(REST_BV_RISK_MAX, value))


def normalize_rest_total_risk(raw: Any) -> float:
    try:
        value = float(REST_TOTAL_RISK_DEFAULT if raw is None else raw)
    except (TypeError, ValueError):
        value = REST_TOTAL_RISK_DEFAULT
    return max(0.0, min(REST_TOTAL_RISK_MAX, value))


def normalize_rest_weather_buffer_max_kw(raw: Any) -> float:
    """Deckel des Wetterpuffers in kW. Default 0,5; Spanne 0 … 5."""
    try:
        value = float(
            REST_WEATHER_BUFFER_DEFAULT_KW if raw is None or raw == "" else raw
        )
    except (TypeError, ValueError):
        value = REST_WEATHER_BUFFER_DEFAULT_KW
    return round(max(0.0, min(REST_WEATHER_BUFFER_LIMIT_KW, value)), 3)


def socmin_wall_boundary_percent(min_soc_percent: float) -> float:
    """Oberkante des Linearbands. Darunter beginnt die Gegenregelung."""
    return float(min_soc_percent) + FORWARD_BUFFER_BAND_PCT


def socmin_wall_kw(
    soc_percent: float,
    storage_kwh: float,
    min_soc_percent: float,
) -> float:
    """kW über 24 Stunden, die den Speicher exakt auf die Bandoberkante heben.

    Liegt der SoC schon auf oder über der Grenze, ist die Wand 0.
    Socmin selbst ist keine Halteposition.
    """
    storage = max(0.0, _f(storage_kwh))
    if storage <= 0:
        return 0.0
    boundary = socmin_wall_boundary_percent(min_soc_percent)
    if _f(soc_percent) + 1e-9 >= boundary:
        return 0.0
    gap_kwh = (boundary - _f(soc_percent)) / 100.0 * storage
    return gap_kwh / HOURS


def rest_pv_scarcity(
    load_kwh: Optional[float],
    pv_credit_kwh: Optional[float],
) -> float:
    """0 = genug PV-Gutschrift (schönes Wetter), 1 = Last ungedeckt (schlecht)."""
    load = max(0.0, _f(load_kwh))
    if load <= 0.0:
        return 0.0
    credit = max(0.0, _f(pv_credit_kwh))
    return max(0.0, min(1.0, 1.0 - credit / load))


def rest_weather_buffer_kw(
    *,
    soc_percent: float,
    storage_kwh: float,
    soc_setpoint_percent: float,
    load_kwh: Optional[float],
    pv_credit_kwh: Optional[float],
    total_risk_percent: float = REST_TOTAL_RISK_DEFAULT,
    buffer_max_kw: float = REST_WEATHER_BUFFER_DEFAULT_KW,
) -> float:
    """Gleichmäßiger Wetterpuffer bis zum gleitenden SoC-Soll.

    Der Sollwert (z. B. 58 %) ist der Tages-Mittelwert, kein Mitternachtsziel.
    Viel PV: Puffer 0 — Speicher darf vor dem Morgen leerer werden.
    Wenig PV: bis buffer_max_kw extra (skaliert mit Gesamtrisiko und Knappheit),
    aber nie mehr als der über 24 h verteilte Raum bis zum Soll.
    buffer_max_kw kommt aus targets.rest_weather_buffer_max_kw.
    """
    scale = normalize_rest_total_risk(total_risk_percent) / 100.0
    if scale <= 0.0:
        return 0.0
    setpoint = normalize_rest_soc_setpoint(soc_setpoint_percent)
    storage = max(0.0, _f(storage_kwh))
    soc = _f(soc_percent)
    if storage <= 0.0 or soc + 1e-9 >= setpoint:
        return 0.0
    scarcity = rest_pv_scarcity(load_kwh, pv_credit_kwh)
    if scarcity <= 0.0:
        return 0.0
    room_kw = (setpoint - soc) / 100.0 * storage / HOURS * scale
    capped = (
        normalize_rest_weather_buffer_max_kw(buffer_max_kw) * scarcity * scale
    )
    return max(0.0, min(room_kw, capped))


def rest_of_recent_days_kw(
    *,
    forward_kw: Optional[float],
    soc_percent: Optional[float],
    storage_kwh: Optional[float],
    min_soc_percent: float,
    load_kwh: Optional[float],
    soc_setpoint_percent: float = REST_SOC_SETPOINT_DEFAULT,
    bv_risk_tomorrow_percent: float = 0.0,
    bv_risk_day_after_percent: float = 0.0,
    total_risk_percent: float = REST_TOTAL_RISK_DEFAULT,
    pv_credit_kwh: Optional[float] = None,
    weather_buffer_max_kw: float = REST_WEATHER_BUFFER_DEFAULT_KW,
) -> Optional[float]:
    """Rest der letzten Tage. Der empfohlene Zukauf bleibt außen vor.

    forward_kw ist der geglättete Empfohlene-Zukauf-Wert. Darauf liegen
    BV-Risiko und ein linearer Wetterpuffer bis zum gleitenden SoC-Soll.
    Keine Mitternachts-Erholung auf den Morgen-SoC.
    Rutscht das Ergebnis unter die Bandoberkante, hält die Gegenregelung
    es exakt auf dieser Grenze. Socmin wird nicht angefahren.
    """
    if forward_kw is None or soc_percent is None or storage_kwh is None:
        return None
    scale = normalize_rest_total_risk(total_risk_percent) / 100.0
    tomorrow = normalize_rest_bv_risk(bv_risk_tomorrow_percent) / 100.0 * scale
    day_after = normalize_rest_bv_risk(bv_risk_day_after_percent) / 100.0 * scale
    load = max(0.0, _f(load_kwh))
    risk_kw = load * (
        FORWARD_PV_TOMORROW_W * tomorrow + FORWARD_PV_DAY_AFTER_W * day_after
    ) / HOURS
    storage = max(0.0, _f(storage_kwh))
    soc = _f(soc_percent)
    buffer_kw = rest_weather_buffer_kw(
        soc_percent=soc,
        storage_kwh=storage,
        soc_setpoint_percent=soc_setpoint_percent,
        load_kwh=load_kwh,
        pv_credit_kwh=pv_credit_kwh,
        total_risk_percent=total_risk_percent,
        buffer_max_kw=weather_buffer_max_kw,
    )
    raw = max(0.0, _f(forward_kw)) + risk_kw + buffer_kw
    wall = socmin_wall_kw(soc, storage, min_soc_percent)
    if wall > 0.0 and raw + 1e-9 < wall:
        return round(wall, 3)
    return round(raw, 3)


def _optional_kwh(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def blend_forward_load_kwh(
    week_kwh: Optional[float],
    weekday_kwh: Optional[float] = None,
    recent_48h_kwh: Optional[float] = None,
) -> Optional[float]:
    """Tageslast aus 48 Stunden, gleichem Wochentag und 7-Tage-Mittel.

    recent_48h_kwh und weekday_kwh sind schon auf 24 Stunden hochgerechnet.
    Fehlt ein Teil, werden die Gewichte der vorhandenen Teile neu normiert.
    """
    week = _optional_kwh(week_kwh)
    weekday = _optional_kwh(weekday_kwh)
    recent = _optional_kwh(recent_48h_kwh)
    if recent is None and weekday is None:
        return week
    surge = (
        recent is not None
        and weekday is not None
        and recent > FORWARD_SURGE_RATIO * weekday
    )
    if surge:
        weights = (
            FORWARD_SURGE_RECENT_WEIGHT,
            FORWARD_SURGE_WEEKDAY_WEIGHT,
            FORWARD_SURGE_WEEK_WEIGHT,
        )
    else:
        weights = (FORWARD_RECENT_WEIGHT, FORWARD_WEEKDAY_WEIGHT, FORWARD_WEEK_WEIGHT)
    pieces: List[Tuple[float, float]] = []
    if recent is not None:
        pieces.append((weights[0], recent))
    if weekday is not None:
        pieces.append((weights[1], weekday))
    if week is not None:
        pieces.append((weights[2], week))
    if not pieces:
        return None
    weight = sum(item[0] for item in pieces)
    if weight <= 0:
        return None
    return sum(item[0] * item[1] for item in pieces) / weight


def recent_48h_daily_kwh(
    days: Sequence[Dict[str, Any]],
    today: date,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Ist-Grundverbrauch der letzten 48 Stunden, hochgerechnet auf 24 Stunden."""
    now = now or datetime.now()
    cutoff = now - timedelta(hours=48)
    samples: List[float] = []
    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date == today:
            actual = day.get("today_hourly_actual")
            if not isinstance(actual, list):
                continue
            for hour, value in enumerate(actual[:HOURS]):
                if value is None:
                    continue
                stamp = datetime(day_date.year, day_date.month, day_date.day, hour)
                if stamp < cutoff or stamp > now:
                    continue
                samples.append(max(0.0, _f(value)))
            continue
        if day_date > today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        measured = _measured_hours(hourly)
        if measured < 6:
            continue
        complete = measured >= MIN_HOURS
        for hour, value in enumerate(hourly):
            stamp = datetime(day_date.year, day_date.month, day_date.day, hour)
            if stamp < cutoff or stamp > now:
                continue
            if not complete and value <= 0.02:
                continue
            samples.append(max(0.0, value))
    if len(samples) < 12:
        return None
    return sum(samples) / len(samples) * HOURS


def same_weekday_base_kwh(days: Sequence[Dict[str, Any]], today: date) -> Optional[float]:
    """Mittel der letzten gleichen Wochentage. Samstag und Sonntag bleiben eigene Tage."""
    target = today.weekday()
    totals: List[float] = []
    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date >= today or day_date.weekday() != target:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        total = sum(hourly)
        if _measured_hours(hourly) >= MIN_HOURS and total > 0:
            totals.append(total)
    if not totals:
        return None
    use = totals[-6:]
    return sum(use) / len(use)


def weekday_load_kwh(
    days: Sequence[Dict[str, Any]],
    today: date,
    base_dir: Optional[str] = None,
) -> Optional[float]:
    """Wochentagsprofil aus dem Archiv, sonst die gleichen Wochentage in days."""
    if base_dir:
        try:
            from control_algorithm.consumption_history import weekday_base_consumption_detail

            detail = weekday_base_consumption_detail(base_dir, today)
            total = float(detail.get("total_kwh") or 0)
            if int(detail.get("sample_count") or 0) > 0 and total > 0:
                return total
        except Exception:
            pass
    return same_weekday_base_kwh(days, today)


def buffer_band_factor(soc_percent: float, min_soc_percent: float, width: float = FORWARD_BUFFER_BAND_PCT) -> float:
    """1 am Min-SoC, 0 am oberen Bandrand, dazwischen linear. Darüber und im Band ohne Sprung."""
    span = float(width)
    if span <= 0:
        return 0.0
    distance = float(soc_percent) - float(min_soc_percent)
    if distance <= 0:
        return 1.0
    if distance >= span:
        return 0.0
    return 1.0 - distance / span


def buffer_band_extra_kw(base_kw: float, soc_percent: float, min_soc_percent: float) -> float:
    """extra = Basislast × (1 − Abstand zum Min-SoC / Pufferbreite)."""
    return max(0.0, float(base_kw)) * buffer_band_factor(soc_percent, min_soc_percent)


def _hour_is_night(hour: int, pv_hourly: Optional[Sequence[float]] = None) -> bool:
    if pv_hourly is not None and hour < len(pv_hourly):
        try:
            return float(pv_hourly[hour]) < PURCHASE_PV_HOUR_KWH
        except (TypeError, ValueError):
            pass
    return hour < 7 or hour >= 18


def night_kwh_from_hourly(
    hourly: Sequence[float],
    pv_hourly: Optional[Sequence[float]] = None,
) -> float:
    """Summe der Nachtstunden eines Tagesprofils."""
    total = 0.0
    for hour, value in enumerate(list(hourly)[:HOURS]):
        if _hour_is_night(hour, pv_hourly):
            total += max(0.0, _f(value))
    return total


def recent_night_base_kwh(
    days: Sequence[Dict[str, Any]],
    today: date,
    lookback: int = NIGHT_LOOKBACK_DAYS,
) -> Optional[float]:
    """Mittlerer Nacht-Grundverbrauch der letzten vollen Tage."""
    nights: List[float] = []
    for day in reversed(list(days)):
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date >= today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        if _measured_hours(hourly) < MIN_HOURS:
            continue
        pv_raw = day.get("pv_hourly")
        pv = _hourly_or_zero(pv_raw) if isinstance(pv_raw, list) and len(pv_raw) >= HOURS else None
        night = night_kwh_from_hourly(hourly, pv)
        if night > 0:
            nights.append(night)
        if len(nights) >= max(1, int(lookback)):
            break
    if not nights:
        return None
    return sum(nights) / len(nights)


def night_bridge_kw(
    *,
    load_kwh: float,
    night_kwh: Optional[float],
    hours_until_sun: float,
    headroom_kwh: float,
    daylight: bool,
) -> float:
    """Zukauf, der den 35-Prozent-Boden über die Restnacht hält.

    Nur nachts. PV von morgen deckt das nicht. Braucht die erwartete Nachtlast
    mehr Energie als den Abstand zum Boden, steigt der Dauerzukauf schon vorher.
    """
    if daylight:
        return 0.0
    horizon = max(1.0, float(hours_until_sun))
    if night_kwh is not None and float(night_kwh) > 0:
        e_load = float(night_kwh) * min(1.0, horizon / NIGHT_SPAN_HOURS)
    else:
        e_load = (max(0.0, float(load_kwh)) / HOURS) * horizon
    e_floor = max(0.0, e_load - max(0.0, float(headroom_kwh)))
    if e_floor < PURCHASE_FLOOR_SKIP_KWH:
        return 0.0
    return e_floor / horizon


def plan_recovery_kw(
    soc_percent: float,
    plan_soc_percent: Optional[float],
    storage_kwh: float,
    hours_until_due: Optional[float],
) -> float:
    """Fehlende kWh bis zum Tagesbeginn-SoC, verteilt auf die Restzeit.

    Kein Sprung auf den maximalen Netzbezug. Die Anzeige glättet den Wert
    danach schrittweise. Unter einer Stunde Restzeit wird nicht enger als
    auf eine Stunde gerechnet, damit die letzte Stunde nicht zum Cap schnellt.
    """
    if plan_soc_percent is None or hours_until_due is None:
        return 0.0
    try:
        plan = float(plan_soc_percent)
        hours = float(hours_until_due)
        soc = float(soc_percent)
        storage = float(storage_kwh)
    except (TypeError, ValueError):
        return 0.0
    if storage <= 0 or hours <= 0:
        return 0.0
    gap = plan - soc
    if gap <= 0.05:
        return 0.0
    hours = max(hours, 1.0)
    return (gap / 100.0) * storage / hours


def resolve_day_plan(
    state: Dict[str, Any],
    today: date,
    now: datetime,
    current_soc: Optional[float],
) -> Tuple[Dict[str, Any], Optional[float], Optional[float]]:
    """SoC-Soll vom ersten Wert des Kalendertags, fällig zur nächsten Tageswende."""
    raw = state.get("day_plan") if isinstance(state.get("day_plan"), dict) else {}
    plan = dict(raw or {})
    same_day = str(plan.get("date") or "") == today.isoformat()
    anchored: Optional[float] = None
    if same_day and plan.get("soc_percent") is not None:
        try:
            anchored = float(plan["soc_percent"])
        except (TypeError, ValueError):
            anchored = None
    if anchored is None and current_soc is not None:
        anchored = round(float(current_soc), 2)
    if anchored is None:
        return plan, None, None
    plan = {"date": today.isoformat(), "soc_percent": round(float(anchored), 2)}
    due = datetime.combine(today + timedelta(days=1), datetime.min.time())
    hours = (due - now).total_seconds() / 3600.0
    return plan, float(plan["soc_percent"]), hours


def _purchase_step_kw(
    prev_kw: Optional[float],
    gap_kw: float,
    emergency: bool,
    elapsed_sec: float,
    *,
    confirmed: bool,
) -> float:
    """Anteil der Lücke in der verstrichenen Zeit.

    Der Relativanteil ist ein Teil der Lücke je Rechenintervall und darf den
    Absolutwert übersteigen. Der Absolutwert ist die Untergrenze, sobald
    mindestens ein Intervall vergangen ist, nicht mehr die Obergrenze.
    Ein Schritt unter 0,05 kW wird nicht ausgeführt.
    """
    gap = abs(float(gap_kw))
    if gap <= 0:
        return 0.0
    if prev_kw is None:
        return gap
    rel = FORWARD_SMOOTH_FAST_REL if (confirmed or emergency) else FORWARD_SMOOTH_REL
    rel = min(0.95, max(0.0, float(rel)))
    window = max(1.0, FORWARD_REFRESH.total_seconds())
    windows = max(0.0, float(elapsed_sec)) / window
    alpha = 1.0 - ((1.0 - rel) ** windows) if windows > 0 else 0.0
    step = alpha * gap
    if windows >= 1.0:
        floor = FORWARD_SMOOTH_EMERGENCY_ABS if emergency else FORWARD_SMOOTH_ABS
        step = max(step, floor)
    if 0.0 < step < FORWARD_DEADBAND_KW:
        return 0.0
    return min(gap, step)


def _forecast_hour(key: Any) -> Optional[int]:
    try:
        hour = int(str(key).replace("h", ""))
    except (TypeError, ValueError):
        return None
    if hour < 0 or hour >= HOURS:
        return None
    return hour


def _parsed_forecast_hours(hours: Any) -> Optional[Dict[int, float]]:
    if not isinstance(hours, dict) or not hours:
        return None
    parsed: Dict[int, float] = {}
    for key, val in hours.items():
        hour = _forecast_hour(key)
        if hour is None:
            continue
        try:
            kwh = float(val or 0)
        except (TypeError, ValueError):
            continue
        if kwh < 0:
            continue
        parsed[hour] = kwh
    if not parsed:
        return None
    return parsed


def _hours_for_today_split(
    hours: Any,
    day_total: Optional[float] = None,
) -> Optional[Dict[int, float]]:
    """Stundenprognose, sonst der Tagesertrag auf die Tageslichtkurve gelegt.

    Tagesertrag minus Ist ist keine Stundenaufteilung: der kleine Ist-Wert
    ließe die ausgefallene Vergangenheit als noch kommende Energie stehen.
    """
    parsed = _parsed_forecast_hours(hours)
    if parsed is not None:
        return parsed
    if day_total is None or day_total == "":
        return None
    try:
        total = float(day_total)
    except (TypeError, ValueError):
        return None
    if total < 0:
        return None
    spread = spread_daily_kwh(total)
    return {hour: spread[hour] for hour in range(HOURS)}


def _hour_elapsed_fraction(now: datetime) -> float:
    elapsed = (now.minute + now.second / 60.0) / 60.0
    return max(0.0, min(1.0, elapsed))


def _split_today_forecast(hours_map: Dict[int, float], now: datetime) -> Tuple[float, float]:
    """Zukunft ab jetzt und Prognose der schon vergangenen Anteile.

    Beides zusammen ist die Tagesprognose. Das Ist ersetzt nur den
    vergangenen Teil, der zukünftige Forecast bleibt der Forecast.
    """
    elapsed = _hour_elapsed_fraction(now)
    future = 0.0
    past = 0.0
    for hour, kwh in hours_map.items():
        if hour > now.hour:
            future += kwh
        elif hour < now.hour:
            past += kwh
        else:
            future += kwh * (1.0 - elapsed)
            past += kwh * elapsed
    return future, past


def remaining_today_pv_kwh(hours: Any, now: datetime) -> Optional[float]:
    """Prognose-kWh ab jetzt. Die laufende Stunde nur anteilig, Vergangenheit nicht."""
    parsed = _parsed_forecast_hours(hours)
    if parsed is None:
        return None
    future, _past = _split_today_forecast(parsed, now)
    return future


def today_pv_shortfall_kwh(
    hours: Any,
    now: datetime,
    actual_so_far: Optional[float] = None,
    day_total: Optional[float] = None,
) -> float:
    """Fehlbetrag vergangener Stunden: Prognose minus Ist, mindestens 0.

    Das ist Energie, die fehlt. Sie ist keine PV-Gutschrift. Liegt kein Ist vor,
    wird kein Rückstand erfunden.
    """
    mapped = _hours_for_today_split(hours, day_total)
    if not mapped or actual_so_far is None or actual_so_far == "":
        return 0.0
    _future, past = _split_today_forecast(mapped, now)
    return max(0.0, past - max(0.0, _f(actual_so_far)))


def forecast_rest_today_kwh(
    hours: Any,
    now: datetime,
    day_total: Optional[float] = None,
    actual_so_far: Optional[float] = None,
) -> Optional[float]:
    """Prognose von jetzt bis Tagesende. Die laufende Stunde nur anteilig.

    Das Ist zieht diese Zukunft nicht herunter und der Tagesertrag wird nicht
    um das Ist gekürzt. Ein Rückstand steckt in today_pv_shortfall_kwh.
    actual_so_far bleibt in der Signatur, damit Aufrufer ihn nicht hier als
    Gutschrift abziehen.
    """
    del actual_so_far
    mapped = _hours_for_today_split(hours, day_total)
    if mapped is None:
        return None
    future, _past = _split_today_forecast(mapped, now)
    return future


def safety_horizon_house_kwh(
    today_hourly: Sequence[float],
    tomorrow_hourly: Sequence[float],
    now: datetime,
) -> float:
    """Rest des heutigen Stundenprofils bis Mitternacht plus der ganze nächste Tag."""
    start_m = now.hour * 60.0 + now.minute + now.second / 60.0
    total = 0.0
    for hour, raw in enumerate(list(today_hourly)[:HOURS]):
        begin = hour * 60.0
        end = begin + 60.0
        overlap = min(end, 24.0 * 60.0) - max(begin, start_m)
        if overlap > 0:
            total += max(0.0, _f(raw)) * (overlap / 60.0)
    for raw in list(tomorrow_hourly)[:HOURS]:
        total += max(0.0, _f(raw))
    return round(total, 4)


def safety_feed_kw(
    pv_blend_kwh: float,
    trust: float,
    relief_kwh: float,
    house_kwh: float,
    floor_shortfall_kwh: float = 0.0,
    night_bridge_kw: float = 0.0,
) -> float:
    """Sicherheitswert in kW. Positiv = Überschuss, negativ = Bezug.

    Über dem Boden: (PV-Mischung mal Vertrauen plus Entlastung minus Haus) / 24,
    mindestens 0. Unter dem 35-Prozent-Boden oder wenn der Nachtpuffer nicht
    reicht, wird Bezug ausgegeben. PV darf diesen Bezug nicht zudecken.
    """
    shortfall = max(0.0, _f(floor_shortfall_kwh))
    bridge = max(0.0, _f(night_bridge_kw))
    bezug = max(shortfall / HOURS, bridge)
    if bezug > 0.0:
        return round(-bezug, 3)
    credited = max(0.0, _f(pv_blend_kwh)) * max(0.0, _f(trust)) + max(0.0, _f(relief_kwh))
    gap = credited - max(0.0, _f(house_kwh))
    return round(max(0.0, gap) / HOURS, 3)


def forward_purchase_kw(
    *,
    soc_percent: Optional[float],
    storage_kwh: Optional[float],
    min_soc_percent: float,
    daily_base_kwh: Optional[float],
    base_load_scale: float,
    tomorrow_pv_kwh: Optional[float],
    day_after_pv_kwh: Optional[float],
    forecast_trust: float,
    hours_until_sun: float,
    today_pv_kwh: Optional[float] = None,
    today_shortfall_kwh: Optional[float] = None,
    weekday_kwh: Optional[float] = None,
    recent_48h_kwh: Optional[float] = None,
    daylight: Optional[bool] = None,
    max_soc_percent: float = 95.0,
    plan_soc_percent: Optional[float] = None,
    hours_until_plan: Optional[float] = None,
    house_kwh: Optional[float] = None,
    night_kwh: Optional[float] = None,
    soc_setpoint_percent: float = REST_SOC_SETPOINT_DEFAULT,
    bv_risk_tomorrow_percent: float = 0.0,
    bv_risk_day_after_percent: float = 0.0,
    total_risk_percent: float = REST_TOTAL_RISK_DEFAULT,
    weather_buffer_max_kw: float = REST_WEATHER_BUFFER_DEFAULT_KW,
) -> Dict[str, Any]:
    """Dauer-Zukauf mit PV-Wetterprognose (Open-Meteo über morgen/übermorgen).

    Die Rest-Regler ändern kw nicht. Sie stecken nur in new_risk_kw.

    Last = Mischung aus 48 Stunden, Wochentag und 7-Tage-Mittel, mal base_load_scale.
    Zukauf = (Last − PV-Gutschrift − Speicher über dem Pufferband) / 24, Tag und Nacht.
    PV-Gutschrift = (1,0×Rest heute nur am Tag + 0,6×morgen + 0,4×übermorgen) × forecast_trust,
    gedeckelt bei der Last. Deckt die Prognose die Last (oder füllt bis Max-SoC), sinkt
    der Soll Richtung 0. today_shortfall_kwh erhöht nur am Tag den Zukauf.
    Keine Mitternachts-Erholung auf den Morgen-SoC — der gleitende SoC-Soll
    und der Wetterpuffer gehören nur zum Rest der letzten Tage. Nachts hält der
    Nachtboden den Abstand zum 35-Prozent-Boden:
    reicht der Puffer für die erwartete Nachtlast nicht, steigt der Zukauf schon
    vorher. PV von morgen deckt das nicht. Einspeisung/Überschuss bleibt Sache
    des Steuerungsalgorithmus.
    """
    empty: Dict[str, Any] = {
        "kw": None,
        "p_raw": None,
        "p_floor": 0.0,
        "p_night": None,
        "p_day": None,
        "p_held": None,
        "load_kwh": None,
        "pv_credit_kwh": None,
        "relief_kwh": None,
        "deficit_kwh": None,
        "headroom_kwh": None,
        "min_soc_percent": None,
        "hours_until_sun": None,
        "short": False,
        "daylight": None,
        "cap_kw": None,
        "night_bridge_kw": None,
        "night_kwh": None,
    }
    blended = blend_forward_load_kwh(daily_base_kwh, weekday_kwh, recent_48h_kwh)
    if blended is None or blended <= 0:
        return empty
    if storage_kwh is None or storage_kwh <= 0 or soc_percent is None:
        return empty
    chosen_min = normalize_purchase_min_soc(min_soc_percent)
    min_soc = hard_min_soc_percent(min_soc_percent) if chosen_min is None else chosen_min
    try:
        scale = float(base_load_scale)
    except (TypeError, ValueError):
        scale = 1.0
    scale = max(0.5, min(2.0, scale))
    load_kwh = max(0.0, float(blended) * scale)
    trust = _clamp_kw(_f(forecast_trust, 0.85), 0.3, 1.0)
    pv_tom = max(0.0, _f(tomorrow_pv_kwh))
    pv_after = max(0.0, _f(day_after_pv_kwh))
    if tomorrow_pv_kwh is None and day_after_pv_kwh is None:
        forward_blend = 0.0
    elif day_after_pv_kwh is None:
        forward_blend = pv_tom
    elif tomorrow_pv_kwh is None:
        forward_blend = pv_after
    else:
        forward_blend = FORWARD_PV_TOMORROW_W * pv_tom + FORWARD_PV_DAY_AFTER_W * pv_after
    if daylight is None:
        daylight = float(hours_until_sun) > 8.0
    else:
        daylight = bool(daylight)
    today_kwh = 0.0 if today_pv_kwh is None else max(0.0, _f(today_pv_kwh))
    # Heutiger Rest nur am Tag. Nachts zählen nur morgen/übermorgen aus der Wetterprognose.
    shortfall_kwh = max(0.0, _f(today_shortfall_kwh)) if daylight else 0.0
    pv_blend = forward_blend + (FORWARD_PV_TODAY_W * today_kwh if daylight else 0.0)
    pv_credit = min(load_kwh, pv_blend * trust)
    storage = float(storage_kwh)
    soc = float(soc_percent)
    # Abstand zum Boden bleibt vorzeichenbehaftet. Nur die Entlastung über
    # dem Boden ist nach oben begrenzt. Der Fehlbetrag darunter geht in den
    # Sicherheitswert und wird nicht auf null geklemmt.
    soc_delta_kwh = (soc - min_soc) / 100.0 * storage
    headroom = max(0.0, soc_delta_kwh)
    floor_shortfall_kwh = max(0.0, -soc_delta_kwh)
    band_kwh = FORWARD_BUFFER_BAND_PCT / 100.0 * storage
    usable = max(0.0, headroom - band_kwh)
    base_kw = load_kwh / HOURS
    # Referenz ohne PV (Anzeige). Der aktive Soll nutzt immer die Prognose-Gutschrift.
    # Der lineare Bandzuschlag am Mindest-SoC ist kein Zukauf mehr.
    p_night = base_kw
    p_day = max(0.0, load_kwh - pv_credit - usable) / HOURS
    try:
        max_soc = float(max_soc_percent)
    except (TypeError, ValueError):
        max_soc = 95.0
    if max_soc <= 0:
        max_soc = 95.0
    max_kwh = max_soc / 100.0 * storage
    stored_kwh = max(0.0, soc / 100.0 * storage)
    room_to_max = max(0.0, max_kwh - stored_kwh)
    pv_fills = stored_kwh + pv_blend >= max_kwh
    if pv_fills:
        p_day = 0.0
    if room_to_max <= 0:
        p_night = 0.0
        p_day = 0.0
    else:
        p_night = min(p_night, room_to_max)
        p_day = min(p_day, room_to_max)
        # Rückstand in kWh, Zukauf in kW über dieselbe Tageslänge. Die
        # PV-Gutschrift und der Volllade-Deckel rechnen ihn nicht auf 0.
        if shortfall_kwh > 0.0:
            p_day = min(room_to_max, p_day + shortfall_kwh / HOURS)
    # Keine Mitternachts-Erholung auf den Morgen-SoC. Der gleitende SoC-Soll
    # und der Wetterpuffer stecken nur in new_risk_kw (Rest der letzten Tage).
    recovery = 0.0
    horizon = max(1.0, float(hours_until_sun))
    bridge = night_bridge_kw(
        load_kwh=load_kwh,
        night_kwh=night_kwh,
        hours_until_sun=horizon,
        headroom_kwh=headroom,
        daylight=bool(daylight),
    )
    if room_to_max > 0 and bridge > 0:
        bridge = min(room_to_max, bridge)
    else:
        bridge = 0.0
    # Sicherheitsfeld: früherer Eingriff (Boden plus Reserve), deshalb höherer Bezug.
    safety_headroom = max(
        0.0,
        (soc - min_soc - SAFETY_NIGHT_RESERVE_PCT) / 100.0 * storage,
    )
    safety_bridge = night_bridge_kw(
        load_kwh=load_kwh,
        night_kwh=night_kwh,
        hours_until_sun=horizon,
        headroom_kwh=safety_headroom,
        daylight=bool(daylight),
    )
    if room_to_max > 0 and safety_bridge > 0:
        safety_bridge = min(room_to_max, safety_bridge)
    else:
        safety_bridge = 0.0
    today_trusted = today_kwh * trust if daylight else 0.0
    # Prognose deckt Last oder füllt bis Max-SoC — Kauf überflüssig.
    # Der Nachtboden bleibt davon unberührt: PV von morgen hilft der Restnacht nicht.
    pull_down = bool(
        bridge <= 0.0
        and (
            (pv_credit + 1e-9 >= load_kwh)
            or (stored_kwh + pv_blend + 1e-9 >= max_kwh)
            or (
                daylight
                and today_kwh > 0.0
                and (today_trusted + 1e-9 >= load_kwh or stored_kwh + today_kwh >= max_kwh)
            )
        )
    )
    active = max(p_day, bridge)
    # Kein Leistungsdeckel: der empfohlene Zukauf folgt der vollen benötigten Leistung.
    held = max(0.0, float(active))
    shown = round(_round_step(held, PURCHASE_STEP_KW), 2)
    applied_credit = pv_credit
    return {
        "kw": shown,
        "p_raw": round(active, 3),
        "p_floor": round(bridge, 3),
        "p_night": round(p_night, 3),
        "p_day": round(p_day, 3),
        "p_held": round(held, 3),
        "load_kwh": round(load_kwh, 2),
        "pv_credit_kwh": round(applied_credit, 2),
        "relief_kwh": round(usable, 2),
        "deficit_kwh": round(max(0.0, active) * HOURS, 2),
        "headroom_kwh": round(headroom, 2),
        "min_soc_percent": round(min_soc, 1),
        "hours_until_sun": round(horizon, 2),
        "short": bool(bridge > 0.02),
        "extra_kw": 0.0,
        "plan_soc_percent": None if plan_soc_percent is None else round(float(plan_soc_percent), 2),
        "plan_recovery_kw": 0.0,
        "night_bridge_kw": round(bridge, 3),
        "night_kwh": None if night_kwh is None else round(max(0.0, _f(night_kwh)), 2),
        "band_factor": round(buffer_band_factor(soc, min_soc), 3),
        "daylight": bool(daylight),
        "cap_kw": None,
        "base_load_scale": round(scale, 4),
        "forecast_trust": round(trust, 3),
        "pv_blend_kwh": round(pv_blend, 2),
        "safety_base_kw": safety_feed_kw(
            pv_blend,
            trust,
            usable,
            0.0 if house_kwh is None else house_kwh,
            floor_shortfall_kwh,
            safety_bridge,
        ),
        "safety_house_kwh": None if house_kwh is None else round(max(0.0, _f(house_kwh)), 2),
        # Vorläufig; _forward_for_report setzt new_risk_kw nach der Glättung neu.
        "new_risk_kw": rest_of_recent_days_kw(
            forward_kw=shown,
            soc_percent=soc_percent,
            storage_kwh=storage_kwh,
            min_soc_percent=min_soc,
            load_kwh=load_kwh,
            soc_setpoint_percent=soc_setpoint_percent,
            bv_risk_tomorrow_percent=bv_risk_tomorrow_percent,
            bv_risk_day_after_percent=bv_risk_day_after_percent,
            total_risk_percent=total_risk_percent,
            pv_credit_kwh=round(applied_credit, 2),
            weather_buffer_max_kw=weather_buffer_max_kw,
        ),
        "today_pv_kwh": None if today_pv_kwh is None else round(today_kwh, 2),
        "tomorrow_pv_kwh": None if tomorrow_pv_kwh is None else round(pv_tom, 2),
        "day_after_pv_kwh": None if day_after_pv_kwh is None else round(pv_after, 2),
        "pv_w_today": FORWARD_PV_TODAY_W,
        "pv_w_tomorrow": FORWARD_PV_TOMORROW_W,
        "pv_w_day_after": FORWARD_PV_DAY_AFTER_W,
        "today_shortfall_kwh": round(shortfall_kwh, 2),
        "pull_down": pull_down,
        "recent_48h_kwh": round(recent_48h_kwh, 2) if _optional_kwh(recent_48h_kwh) else None,
        "weekday_kwh": round(weekday_kwh, 2) if _optional_kwh(weekday_kwh) else None,
    }


def _smooth_elapsed_sec(prev: Optional[Dict[str, Any]], now: datetime) -> float:
    refreshed = _parsed_stamp((prev or {}).get("updated_at"))
    if refreshed is None:
        return FORWARD_REFRESH.total_seconds()
    try:
        return max(0.0, (now - refreshed).total_seconds())
    except TypeError:
        return FORWARD_REFRESH.total_seconds()


def _forward_gap_is_confirmed(
    prev: Optional[Dict[str, Any]],
    target: float,
    emergency: bool,
) -> bool:
    """True, wenn der Zielwert kein einzelner neuer Ausreißer ist.

    Bestätigt heißt: Notlage unter dem Mindest-SoC, die Anzeige hängt schon
    hinter dem Soll (floored), oder der gespeicherte Rohwert ist derselbe.
    """
    prev = prev or {}
    if emergency or bool(prev.get("floored")):
        return True
    try:
        prev_raw = float(prev["raw_kw"]) if prev.get("raw_kw") is not None else None
    except (TypeError, ValueError):
        return False
    if prev_raw is None:
        return False
    return abs(prev_raw - float(target)) < FORWARD_DEADBAND_KW


def _forward_hold_active(
    prev: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
    *,
    confirmed: bool = False,
) -> bool:
    """True nur für einen noch nicht bestätigten Zielwert in der ersten halben Minute.

    Bestätigte Lücken werden nicht festgehalten. Die halbe Minute filtert einen
    zweiten Aufruf im selben Rechenintervall, nicht einen Abstand von Stunden.
    """
    if confirmed:
        return False
    prev = prev or {}
    if prev.get("kw") is None:
        return False
    refreshed = _parsed_stamp(prev.get("updated_at"))
    if refreshed is None:
        return False
    now = now or datetime.now()
    try:
        return now - refreshed < (FORWARD_REFRESH / 2)
    except TypeError:
        return False


def apply_forward_smooth(
    prev: Optional[Dict[str, Any]],
    raw_kw: Optional[float],
    floor_kw: float,
    *,
    now: Optional[datetime] = None,
    emergency: bool = False,
    pull_down: bool = False,
) -> Dict[str, Any]:
    """Zieht den angezeigten Dauerzukauf zum frischen Soll nach.

    Unter 0,05 kW bleibt der angezeigte Wert stehen. Ein Zielwert, der zum
    ersten Mal auftaucht, nimmt in der ersten halben Minute nicht mit und
    danach nur einen Teil der Lücke, damit ein einzelner Ausreißer nicht
    auf den vollen Wert springt. Liegt derselbe Rohwert schon an, ist die
    Anzeige abgehängt oder der Speicher unter dem Mindest-SoC, schließt der
    größere Anteil die Lücke in wenigen Minuten.

    Deckt der noch erwartete Rest von heute die Last, entfällt das Nachziehen
    und der Soll springt auf den neuen Zielwert. Sonst bliebe ein Überschuss-Tag
    auf dem alten hohen Zukauf, obwohl der Zielwert schon bei 0 liegt.
    """
    now = now or datetime.now()
    prev = dict(prev or {})
    try:
        prev_kw = float(prev["kw"]) if prev.get("kw") is not None else None
    except (TypeError, ValueError):
        prev_kw = None
    surplus_pull = (
        bool(pull_down)
        and raw_kw is not None
        and prev_kw is not None
        and float(raw_kw) + FORWARD_DEADBAND_KW < float(prev_kw)
    )
    if raw_kw is None:
        return {
            "kw": prev_kw,
            "raw_kw": None,
            "floor_kw": round(max(0.0, float(floor_kw)), 3),
            "updated": False,
            "updated_at": prev.get("updated_at"),
            "floored": False,
        }
    target = max(0.0, float(raw_kw))
    floor = max(0.0, float(floor_kw))
    aimed = max(target, floor)
    confirmed = _forward_gap_is_confirmed(prev, target, emergency)
    if _forward_hold_active(prev, now, confirmed=confirmed) and not surplus_pull:
        return {
            "kw": prev_kw,
            "raw_kw": round(target, 3),
            "floor_kw": round(floor, 3),
            "smoothed_kw": prev.get("smoothed_kw", prev_kw),
            "updated": False,
            "updated_at": prev.get("updated_at"),
            "floored": bool(prev.get("floored")),
        }
    if prev_kw is None:
        shown = round(_round_step(aimed, PURCHASE_STEP_KW), 2)
        changed = True
    else:
        delta = aimed - float(prev_kw)
        if abs(delta) < FORWARD_DEADBAND_KW:
            shown = round(float(prev_kw), 2)
            changed = False
        else:
            elapsed = _smooth_elapsed_sec(prev, now)
            step = _purchase_step_kw(
                prev_kw,
                delta,
                emergency,
                elapsed,
                confirmed=confirmed,
            )
            if surplus_pull and delta < 0:
                step = abs(delta)
            if step <= 0:
                shown = round(float(prev_kw), 2)
                changed = False
            else:
                move = math.copysign(min(abs(delta), step), delta)
                approached = float(prev_kw) + move
                # Der Anlauf unter 0,05 kW ist kein neues Rauschen: der Zielwert ist erreicht.
                if abs(aimed - approached) < FORWARD_DEADBAND_KW:
                    approached = aimed
                shown = round(_round_step(approached, PURCHASE_STEP_KW), 2)
                changed = abs(shown - float(prev_kw)) >= 0.005
    return {
        "kw": shown,
        "raw_kw": round(target, 3),
        "floor_kw": round(floor, 3),
        "smoothed_kw": shown,
        "updated": changed,
        "updated_at": now.isoformat(timespec="seconds") if changed else prev.get("updated_at"),
        # Unter der Totzone hängt die Anzeige nicht hinter dem Soll.
        "floored": bool(shown + FORWARD_DEADBAND_KW < aimed),
    }


def _scale_pv_hour_map(hours: Any, ratio: float) -> Optional[Dict[str, float]]:
    if not isinstance(hours, dict) or not hours:
        return None
    try:
        factor = float(ratio)
    except (TypeError, ValueError):
        factor = 1.0
    factor = max(0.0, factor)
    out: Dict[str, float] = {}
    for key, raw in hours.items():
        try:
            out[str(key)] = round(max(0.0, float(raw or 0.0) * factor), 4)
        except (TypeError, ValueError):
            out[str(key)] = 0.0
    return out


def _switch_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(config, dict):
        return config
    try:
        from control_algorithm.config import load_config

        loaded = load_config()
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _switch_pv_factor(config: Dict[str, Any], algo: Dict[str, Any]) -> float:
    """Dieselbe Band-Dämpfung und derselbe Risikofaktor wie simulate_battery_horizon."""
    from control_algorithm.energy_balance import _planning_band_caps, normalize_risk_factor

    try:
        scale = float((_planning_band_caps(config, algo) or {}).get("pv_scale") or 1.0)
    except Exception:
        scale = 1.0
    risk = normalize_risk_factor(config.get("risk_factor_percent")) / 100.0
    return max(0.0, scale) * max(0.0, risk)


def _switch_hours(algo: Dict[str, Any], day: date, anchor: date) -> Dict[str, float]:
    """Stundenfolge aus _pv_hours_for_date: Override-Stunden, sonst Wetterstunden."""
    from control_algorithm.energy_balance import _pv_hours_for_date

    raw = _pv_hours_for_date(algo, day, anchor=anchor)
    return dict(raw) if isinstance(raw, dict) else {}


def _scale_hour_map(hours: Dict[str, float], factor: float) -> Optional[Dict[str, float]]:
    if not hours:
        return None
    out: Dict[str, float] = {}
    for key, raw in hours.items():
        try:
            out[str(key)] = round(max(0.0, float(raw or 0.0)) * factor, 4)
        except (TypeError, ValueError):
            out[str(key)] = 0.0
    return out


def _hour_sum(hours: Optional[Dict[str, float]]) -> float:
    total = 0.0
    for raw in (hours or {}).values():
        try:
            total += max(0.0, float(raw or 0.0))
        except (TypeError, ValueError):
            continue
    return total


def _historical_so_far_kwh(
    algo: Dict[str, Any], forecast_total: float, until_hour: int
) -> Optional[float]:
    """Median der Ist-Stunden ähnlicher Tage aus yield_history, kumuliert bis jetzt."""
    from statistics import median

    from control_algorithm.pv_pattern_estimate import (
        _find_similar_days,
        _hours_dict,
        _sum_hours,
    )

    history = [
        row
        for row in (algo.get("yield_history") or [])
        if isinstance(row, dict) and not row.get("excluded")
    ]
    similar = _find_similar_days(float(forecast_total or 0), history)
    pool = similar or [
        row for row in history if isinstance(row.get("actual_hours"), dict)
    ]
    sums: List[float] = []
    for row in pool:
        if not row.get("actual_hours"):
            continue
        so_far = _sum_hours(_hours_dict(row.get("actual_hours")), until_hour)
        if so_far > 0:
            sums.append(so_far)
    if not sums:
        return None
    return float(median(sums))


def _actual_so_far_kwh(algo: Dict[str, Any], until_hour: int) -> float:
    from control_algorithm.pv_pattern_estimate import _hours_dict, _sum_hours

    actual = _sum_hours(_hours_dict(algo.get("hour_actual_today")), until_hour)
    try:
        live = float(algo.get("live_pv_kwh_actual"))
    except (TypeError, ValueError):
        live = None
    if live is not None and live > actual:
        actual = live
    return actual


def evaluate_today_pv_anomaly(
    algo: Dict[str, Any],
    unscaled_today: Dict[str, float],
    now: datetime,
    latch: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Abweichung des Ist vom historischen Verlauf. Schreibt den Algorithmus nicht an."""
    today = now.date().isoformat()
    prev = latch if isinstance(latch, dict) and latch.get("date") == today else {}
    if prev.get("stage") == "zero":
        kept = dict(prev)
        kept["stage"] = "zero"
        kept["latched"] = True
        kept["cumulative"] = True
        return kept
    forecast_total = _hour_sum(unscaled_today)
    hist = None
    actual = 0.0
    ratio = None
    if now.hour >= ANOMALY_MIN_HOUR:
        hist = _historical_so_far_kwh(algo, forecast_total, now.hour)
        actual = _actual_so_far_kwh(algo, now.hour)
        if hist is not None and hist >= ANOMALY_MIN_HIST_KWH:
            ratio = actual / hist
    stage = "none"
    if ratio is not None and ratio <= ANOMALY_ZERO_RATIO:
        stage = "zero"
    elif ratio is not None and abs(ratio - 1.0) > ANOMALY_PATTERN_DEVIATION:
        stage = "pattern"
    elif (
        prev.get("stage") == "pattern"
        and ratio is not None
        and abs(ratio - 1.0) > ANOMALY_PATTERN_RELEASE
    ):
        stage = "pattern"
    elif prev.get("stage") == "pattern" and ratio is None:
        stage = "pattern"
    pattern_kwh = None
    estimate = algo.get("pv_pattern_estimate")
    if isinstance(estimate, dict) and estimate.get("estimated_kwh") is not None:
        try:
            pattern_kwh = float(estimate["estimated_kwh"])
        except (TypeError, ValueError):
            pattern_kwh = None
    if stage == "pattern" and pattern_kwh is None:
        stage = "none"
    return {
        "date": today,
        "stage": stage,
        "cumulative": True,
        "ratio": None if ratio is None else round(ratio, 4),
        "historical_so_far_kwh": None if hist is None else round(hist, 3),
        "actual_so_far_kwh": round(actual, 3),
        "pattern_kwh": None if pattern_kwh is None else round(pattern_kwh, 3),
        "latched": stage == "zero",
    }


def resolve_forward_pv_inputs(
    algo: Dict[str, Any],
    mode: Any,
    *,
    now: Optional[datetime] = None,
    config: Optional[Dict[str, Any]] = None,
    anomaly_latch: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Schalt-PV aus simulate_battery_horizon, plus die Anomalie nur für diesen Rechner.

    Stunden kommen aus _pv_hours_for_date und werden mit Band-Dämpfung und
    Risikofaktor multipliziert. mode wird ignoriert. Der Algorithmus bleibt unberührt.
    """
    del mode
    now = now or datetime.now()
    algo = algo if isinstance(algo, dict) else {}
    cfg = _switch_config(config)
    factor = _switch_pv_factor(cfg, algo)
    anchor = now.date()
    raw_today = _switch_hours(algo, anchor, anchor)
    raw_tomorrow = _switch_hours(algo, anchor + timedelta(days=1), anchor)
    raw_after = _switch_hours(algo, anchor + timedelta(days=2), anchor)
    unscaled_today_kwh = _hour_sum(raw_today)
    unscaled_tomorrow_kwh = _hour_sum(raw_tomorrow)
    unscaled_after_kwh = _hour_sum(raw_after)
    anomaly = evaluate_today_pv_anomaly(algo, raw_today, now, anomaly_latch)
    stage = anomaly.get("stage")
    if stage == "zero":
        raw_today = {key: 0.0 for key in (raw_today or {"h12": 0.0})}
        source = "anomalie_null"
    elif stage == "pattern":
        base = _hour_sum(raw_today)
        pattern_kwh = anomaly.get("pattern_kwh")
        if base > 0.05 and pattern_kwh is not None:
            stretch = float(pattern_kwh) / base
            raw_today = {
                key: float(value or 0.0) * stretch for key, value in raw_today.items()
            }
        source = "muster"
    else:
        source = "steuerungsalgorithmus"
    today_hours = _scale_hour_map(raw_today, factor)
    tomorrow_hours = _scale_hour_map(raw_tomorrow, factor)
    after_hours = _scale_hour_map(raw_after, factor)
    day_total = 0.0 if stage == "zero" else (
        None if today_hours is None else round(_hour_sum(today_hours), 4)
    )
    tomorrow_pv = None if tomorrow_hours is None else round(_hour_sum(tomorrow_hours), 4)
    day_after_pv = None if after_hours is None else round(_hour_sum(after_hours), 4)
    trust = _clamp_kw(_f(algo.get("forecast_trust"), 0.85), 0.3, 1.0)
    actual_pv = algo.get("live_pv_kwh_actual")
    today_rest = forecast_rest_today_kwh(today_hours, now, day_total, actual_pv)
    today_shortfall = today_pv_shortfall_kwh(today_hours, now, actual_pv, day_total)
    horizon = hours_until_morning_sun(now, today_hours, tomorrow_hours)
    daylight = in_pv_daylight(now, today_hours)
    return {
        "mode": PV_ESTIMATE_MODE_PV,
        "source": source,
        "ratio": round(float(factor), 4),
        "trust": trust,
        "today_kwh": day_total,
        "today_rest_kwh": today_rest,
        "today_shortfall_kwh": today_shortfall,
        "tomorrow_kwh": tomorrow_pv,
        "day_after_kwh": day_after_pv,
        "today_hours": today_hours,
        "tomorrow_hours": tomorrow_hours,
        "hours_until_sun": horizon,
        "daylight": daylight,
        "anomaly": anomaly,
        "oms_today_kwh": None if unscaled_today_kwh <= 0 else round(unscaled_today_kwh, 4),
        "oms_tomorrow_kwh": None if unscaled_tomorrow_kwh <= 0 else round(unscaled_tomorrow_kwh, 4),
        "oms_day_after_kwh": None if unscaled_after_kwh <= 0 else round(unscaled_after_kwh, 4),
    }


def dashboard_yield_anomaly(
    algo: Dict[str, Any],
    config: Optional[Dict[str, Any]] = None,
    latch: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Anzeige für das Kästchen Ertrag heute. Ändert keine Schaltentscheidung."""
    resolved = resolve_forward_pv_inputs(
        algo, None, now=now, config=config, anomaly_latch=latch
    )
    anomaly = resolved.get("anomaly") if isinstance(resolved.get("anomaly"), dict) else {}
    if anomaly.get("stage") == "zero":
        return {
            "anomaly_zero": True,
            "assumed_today_kwh": 0,
            "anomaly_lines": [
                "Eine Anomalie hat gegriffen",
                "Es wird heute erwartet, dass nichts produziert wird.",
            ],
        }
    return {"anomaly_zero": False, "assumed_today_kwh": None, "anomaly_lines": []}


def _forward_for_report(
    days: Sequence[Dict[str, Any]],
    today: date,
    current_soc: Optional[float],
    storage_kwh: Optional[float],
    prev_forward: Optional[Dict[str, Any]] = None,
    base_dir: Optional[str] = None,
    plan_soc_percent: Optional[float] = None,
    hours_until_plan: Optional[float] = None,
    pv_estimate_mode: Any = PV_ESTIMATE_MODE_PV,
    rest_controls: Optional[Dict[str, Any]] = None,
    anomaly_latch: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Baut den angezeigten Dauer-Zukauf aus Steuerungsdaten und Glättung."""
    bases: List[float] = []
    pv_in: Dict[str, Any] = {}
    try:
        from control_algorithm.config import load_config, load_state
        from control_algorithm.soc_calibration import normalize_base_load_scale

        algo = load_state()
        cfg = load_config()
        min_soc = purchase_min_soc_for_calculation(
            (rest_controls or {}).get("purchase_min_soc_percent"),
            cfg.get("min_soc_percent"),
        )
        if storage_kwh is None:
            raw_storage = cfg.get("storage_kwh")
            storage_kwh = None if raw_storage is None else float(raw_storage)
        bases = _complete_base_totals(algo, days, today, FORWARD_LOOKBACK_DAYS)
        daily = sum(bases) / len(bases) if bases else None
        scale = normalize_base_load_scale(algo.get("base_load_scale"))
        now = datetime.now()
        pv_in = resolve_forward_pv_inputs(
            algo,
            pv_estimate_mode,
            now=now,
            config=cfg,
            anomaly_latch=anomaly_latch,
        )
        trust = float(pv_in["trust"])
        tomorrow_pv = pv_in.get("tomorrow_kwh")
        day_after_pv = pv_in.get("day_after_kwh")
        today_hours = pv_in.get("today_hours")
        today_pv = pv_in.get("today_rest_kwh")
        today_shortfall = pv_in.get("today_shortfall_kwh")
        horizon = float(pv_in.get("hours_until_sun") or 1.0)
        daylight = bool(pv_in.get("daylight"))
        try:
            max_soc = float(cfg.get("max_soc_percent"))
        except (TypeError, ValueError):
            max_soc = 95.0
        weekday = weekday_load_kwh(days, today, base_dir)
        recent = recent_48h_daily_kwh(days, today, now)
        night = recent_night_base_kwh(days, today)
        house_kwh = 0.0
        if base_dir:
            try:
                from control_algorithm.consumption_history import (
                    get_weekday_profile,
                    load_history,
                )

                history = load_history(base_dir)
                today_prof = get_weekday_profile(history, now.weekday(), base_dir)
                tomorrow = now.date() + timedelta(days=1)
                tomorrow_prof = get_weekday_profile(history, tomorrow.weekday(), base_dir)
                house_kwh = safety_horizon_house_kwh(
                    today_prof.get("hourly_base_kwh_avg") or [],
                    tomorrow_prof.get("hourly_base_kwh_avg") or [],
                    now,
                )
            except Exception:
                house_kwh = 0.0
    except Exception:
        return {"kw": None, "short": False, "parts": {}, "lock": {}, "days_used": 0}
    parts = forward_purchase_kw(
        soc_percent=current_soc,
        storage_kwh=storage_kwh,
        min_soc_percent=min_soc,
        daily_base_kwh=daily,
        base_load_scale=scale,
        tomorrow_pv_kwh=tomorrow_pv,
        day_after_pv_kwh=day_after_pv,
        today_pv_kwh=today_pv,
        today_shortfall_kwh=today_shortfall,
        forecast_trust=trust,
        hours_until_sun=horizon,
        weekday_kwh=weekday,
        recent_48h_kwh=recent,
        daylight=daylight,
        max_soc_percent=max_soc,
        plan_soc_percent=plan_soc_percent,
        hours_until_plan=hours_until_plan,
        house_kwh=house_kwh,
        night_kwh=night,
        soc_setpoint_percent=(rest_controls or {}).get(
            "rest_soc_setpoint_percent", REST_SOC_SETPOINT_DEFAULT
        ),
        bv_risk_tomorrow_percent=(rest_controls or {}).get(
            "rest_bv_risk_tomorrow_percent", 0.0
        ),
        bv_risk_day_after_percent=(rest_controls or {}).get(
            "rest_bv_risk_day_after_percent", 0.0
        ),
        total_risk_percent=(rest_controls or {}).get(
            "rest_total_risk_percent", REST_TOTAL_RISK_DEFAULT
        ),
        weather_buffer_max_kw=(rest_controls or {}).get(
            "rest_weather_buffer_max_kw", REST_WEATHER_BUFFER_DEFAULT_KW
        ),
    )
    parts = dict(parts)
    parts["pv_estimate_mode"] = pv_in.get("mode") if isinstance(pv_in, dict) else normalize_pv_estimate_mode(pv_estimate_mode)
    parts["pv_estimate_source"] = pv_in.get("source") if isinstance(pv_in, dict) else None
    parts["pv_estimate_ratio"] = pv_in.get("ratio") if isinstance(pv_in, dict) else None
    # Ausgewiesene Tagesproduktion = dieselbe Prognose wie die Hauptsteuerung.
    # Reihenfolge: pv_yield_today_kwh → effektiv → Morgenprognose → OMS-Stunden.
    # pv_credit_kwh bleibt die interne Horizonte-Gutschrift und ist keine Tagesproduktion.
    algo_today = None
    for raw in (
        algo.get("pv_yield_today_kwh"),
        algo.get("pv_effective_today_kwh"),
        algo.get("morning_pv_forecast_kwh"),
        (pv_in or {}).get("oms_today_kwh") if isinstance(pv_in, dict) else None,
        (pv_in or {}).get("today_kwh") if isinstance(pv_in, dict) else None,
    ):
        if raw is None or raw == "":
            continue
        try:
            algo_today = round(max(0.0, float(raw)), 2)
        except (TypeError, ValueError):
            algo_today = None
        if algo_today is not None:
            break
    parts["algo_today_kwh"] = algo_today
    parts["day_production_kwh"] = algo_today
    if isinstance(pv_in, dict):
        for src_key, dst_key in (
            ("oms_tomorrow_kwh", "oms_tomorrow_kwh"),
            ("oms_day_after_kwh", "oms_day_after_kwh"),
            ("today_rest_kwh", "today_rest_kwh"),
        ):
            raw = pv_in.get(src_key)
            if raw is None:
                continue
            try:
                parts[dst_key] = round(max(0.0, float(raw)), 2)
            except (TypeError, ValueError):
                pass
    emergency = current_soc is not None and float(current_soc) < float(min_soc)
    lock = apply_forward_smooth(
        prev_forward,
        parts.get("kw"),
        0.0,
        emergency=emergency,
        pull_down=bool(parts.get("pull_down")),
    )
    if lock.get("kw") is not None:
        parts["kw"] = lock["kw"]
        parts["smoothed_kw"] = lock.get("smoothed_kw")
        parts["floored"] = lock.get("floored")
        parts["days_used"] = len(bases)
    # Rest der letzten Tage rechnet mit dem geglätteten Zukauf, nicht dem Rohwert.
    smoothed_forward = parts.get("kw")
    if smoothed_forward is not None and current_soc is not None and storage_kwh is not None:
        parts["new_risk_kw"] = rest_of_recent_days_kw(
            forward_kw=smoothed_forward,
            soc_percent=current_soc,
            storage_kwh=storage_kwh,
            min_soc_percent=min_soc,
            load_kwh=parts.get("load_kwh"),
            soc_setpoint_percent=(rest_controls or {}).get(
                "rest_soc_setpoint_percent", REST_SOC_SETPOINT_DEFAULT
            ),
            bv_risk_tomorrow_percent=(rest_controls or {}).get(
                "rest_bv_risk_tomorrow_percent", 0.0
            ),
            bv_risk_day_after_percent=(rest_controls or {}).get(
                "rest_bv_risk_day_after_percent", 0.0
            ),
            total_risk_percent=(rest_controls or {}).get(
                "rest_total_risk_percent", REST_TOTAL_RISK_DEFAULT
            ),
            pv_credit_kwh=parts.get("pv_credit_kwh"),
            weather_buffer_max_kw=(rest_controls or {}).get(
                "rest_weather_buffer_max_kw", REST_WEATHER_BUFFER_DEFAULT_KW
            ),
        )
    else:
        parts["new_risk_kw"] = None
    return {
        "kw": lock.get("kw"),
        "short": bool(parts.get("short")),
        "parts": parts,
        "lock": lock,
        "days_used": len(bases),
        "anomaly": pv_in.get("anomaly") if isinstance(pv_in, dict) else None,
    }


def _purchase_for_report(
    days: Sequence[Dict[str, Any]],
    today: date,
    current_soc: Optional[float],
    storage_kwh: Optional[float],
) -> Dict[str, Any]:
    """Liest Prognose und Tageslast einmal und rechnet den angezeigten Zukauf."""
    try:
        from control_algorithm.config import load_config, load_state

        algo = load_state()
        cfg = load_config()
        min_soc = hard_min_soc_percent(cfg.get("min_soc_percent"))
        if storage_kwh is None:
            raw_storage = cfg.get("storage_kwh")
            storage_kwh = None if raw_storage is None else float(raw_storage)
        pv_in = resolve_forward_pv_inputs(algo, None, config=cfg)
        tomorrow_pv = pv_in.get("tomorrow_kwh")
        horizon = float(pv_in.get("hours_until_sun") or 1.0)
        daily = _recent_daily_base_kwh(algo, days, today)
    except Exception:
        return {"kw": None}
    return purchase_setpoint_kw(
        soc_percent=current_soc,
        storage_kwh=storage_kwh,
        min_soc_percent=min_soc,
        daily_base_kwh=daily,
        tomorrow_pv_kwh=tomorrow_pv,
        hours_until_sun=horizon,
    )


def month_shape_factor(daily_kwh: Sequence[float]) -> float:
    """Leichter Sprung: der letzte Monatstag zieht proportional am Mittel.

    Halb der Abstand zum Mittel, halb der Schritt vom Vortag. Begrenzt auf
    ±12 %, damit der Zukauf mit dem Haushalt mitgeht, ohne zu springen.
    Nächsten Monat gilt dieselbe Regel auf dessen ersten Tagen.
    """
    if len(daily_kwh) < 2:
        return 1.0
    mean = sum(float(v) for v in daily_kwh) / len(daily_kwh)
    if mean <= 0.05:
        return 1.0
    latest = float(daily_kwh[-1])
    prev = float(daily_kwh[-2])
    jump = 0.5 * ((latest / mean) - 1.0) + 0.5 * ((latest - prev) / mean)
    return 1.0 + _clamp_kw(jump, -MONTH_SHAPE_LIMIT, MONTH_SHAPE_LIMIT)


def weather_consumption_factor(sun_factors: Sequence[Any]) -> Tuple[float, Optional[float]]:
    """Hebt oder senkt den Zukauf nach dem Tageslicht der nächsten Woche.

    1,0 bei einem hellen Tag (Mittel etwa 0,45). Dunkler hebt, heller senkt,
    höchstens +35 % und −15 %.
    """
    vals: List[float] = []
    for raw in sun_factors:
        if raw is None:
            continue
        try:
            vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    if not vals or CLEAR_DAYLIGHT_SUN <= 0:
        return 1.0, None
    sun = sum(vals) / len(vals)
    tilt = WEATHER_SWING * (CLEAR_DAYLIGHT_SUN - sun) / CLEAR_DAYLIGHT_SUN
    return _clamp_kw(1.0 + tilt, WEATHER_FACTOR_MIN, WEATHER_FACTOR_MAX), sun


def month_open_zukauf_kw(daily_kwh: Sequence[float], sun_factors: Sequence[Any]) -> Optional[float]:
    """kW aus dem Monatsanfang, leicht skaliert, mal Wetterfaktor der nächsten Woche."""
    usable = [max(0.0, float(v)) for v in daily_kwh if v is not None and float(v) > 0]
    if not usable:
        return None
    shape = month_shape_factor(usable)
    factor, _sun = weather_consumption_factor(sun_factors)
    shaped = (sum(usable) / len(usable)) * shape
    return round(max(0.0, shaped / HOURS * factor), 2)


def _opening_month_rows(days: Sequence[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
    """Vollständige Tage unter den ersten drei Kalendertagen des Monats."""
    start = today.replace(day=1)
    end = start + timedelta(days=MONTH_OPEN_DAYS)
    picked: List[Dict[str, Any]] = []
    for day in days:
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date < start or day_date >= end or day_date >= today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        total = sum(hourly)
        if _measured_hours(hourly) < MIN_HOURS or total <= 0:
            continue
        pv_raw = day.get("pv_hourly")
        pv = _hourly_or_zero(pv_raw) if isinstance(pv_raw, list) and len(pv_raw) >= HOURS else None
        night = 0.0
        for hour in range(HOURS):
            if pv is not None:
                is_night = pv[hour] < PURCHASE_PV_HOUR_KWH
            else:
                is_night = hour < 7 or hour >= 18
            if is_night:
                night += hourly[hour]
        picked.append({"date": day_date, "base_kwh": total, "night_kwh": night})
    picked.sort(key=lambda row: row["date"])
    return picked


def month_open_for_report(
    days: Sequence[Dict[str, Any]],
    today: date,
    weather_meta: Optional[Dict[str, Any]],
    current_soc: Optional[float],
    storage_kwh: Optional[float],
    min_soc_percent: Optional[float],
) -> Dict[str, Any]:
    """Nur die Anzeige. Der Dauer-Zukauf ins BMS liest diese Zahl nicht."""
    empty: Dict[str, Any] = {
        "kw": None,
        "short": False,
        "shape": None,
        "weather_factor": None,
        "sun_mean": None,
        "daily_kwh": None,
        "night_kwh": None,
        "days_used": 0,
        "headroom_kwh": None,
    }
    rows = _opening_month_rows(days, today)
    if not rows:
        return empty
    bases = [float(row["base_kwh"]) for row in rows]
    shape = month_shape_factor(bases)
    suns = [
        row.get("sun_factor")
        for row in ((weather_meta or {}).get("days") or [])
        if isinstance(row, dict)
    ]
    factor, sun = weather_consumption_factor(suns)
    mean = sum(bases) / len(bases)
    night_mean = sum(float(row["night_kwh"]) for row in rows) / len(rows)
    night_shaped = night_mean * shape
    headroom = None
    short = False
    if current_soc is not None and storage_kwh is not None and storage_kwh > 0 and min_soc_percent is not None:
        headroom = (float(current_soc) - float(min_soc_percent)) / 100.0 * float(storage_kwh)
        short = night_shaped > max(0.0, headroom)
    return {
        "kw": month_open_zukauf_kw(bases, suns),
        "short": short,
        "shape": round(shape, 3),
        "weather_factor": round(factor, 3),
        "sun_mean": None if sun is None else round(sun, 3),
        "daily_kwh": round(mean, 2),
        "night_kwh": round(night_shaped, 2),
        "days_used": len(rows),
        "headroom_kwh": None if headroom is None else round(headroom, 2),
    }


def last_closed_safety_window(
    now: datetime,
    interval_minutes: int,
) -> Tuple[datetime, datetime]:
    """Letztes vollständig abgeschlossenes Taktfenster, mitternacht-ausgerichtet."""
    minutes = normalize_safety_interval_minutes(interval_minutes)
    midnight = datetime.combine(now.date(), datetime.min.time())
    elapsed = max(0.0, (now - midnight).total_seconds())
    interval_sec = max(60, minutes * 60)
    idx = int(elapsed // interval_sec)
    end = midnight + timedelta(seconds=idx * interval_sec)
    start = end - timedelta(seconds=interval_sec)
    return start, end


def history_profile_hourly(
    days: Sequence[Dict[str, Any]],
    today: date,
    lookback: int = SAFETY_HISTORY_DAYS,
) -> List[Optional[float]]:
    """Mittlerer Stunden-Grundverbrauch der letzten vollen Tage (kWh/h = kW)."""
    totals = [0.0] * HOURS
    counts = [0] * HOURS
    used = 0
    for day in reversed(list(days)):
        try:
            day_date = date.fromisoformat(str(day.get("date") or "")[:10])
        except ValueError:
            continue
        if day_date >= today:
            continue
        hourly = _hourly_or_zero(day.get("base_hourly"))
        if _measured_hours(hourly) < MIN_HOURS:
            continue
        for hour, value in enumerate(hourly[:HOURS]):
            totals[hour] += max(0.0, float(value))
            counts[hour] += 1
        used += 1
        if used >= max(1, int(lookback)):
            break
    out: List[Optional[float]] = [None] * HOURS
    for hour in range(HOURS):
        if counts[hour] <= 0:
            continue
        out[hour] = round(totals[hour] / counts[hour], 4)
    return out


def _hours_covering(start: datetime, end: datetime) -> List[int]:
    hours: List[int] = []
    cursor = start.replace(minute=0, second=0, microsecond=0)
    while cursor < end:
        hours.append(cursor.hour)
        cursor += timedelta(hours=1)
    return hours


def mean_kw_from_hourly(
    hourly: Sequence[Optional[float]],
    start: datetime,
    end: datetime,
) -> Optional[float]:
    """Mittlere Leistung über das Fenster aus Stundenwerten (kWh/h = kW)."""
    if end <= start:
        return None
    hours = _hours_covering(start, end)
    if not hours:
        return None
    vals: List[float] = []
    for hour in hours:
        if hour < 0 or hour >= len(hourly):
            return None
        raw = hourly[hour]
        if raw is None:
            return None
        try:
            vals.append(max(0.0, float(raw)))
        except (TypeError, ValueError):
            return None
    if not vals:
        return None
    return sum(vals) / len(vals)


def actual_kw_from_timeseries(
    samples: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
) -> Optional[float]:
    """Mittlere Grundlast (Betrieb minus Miner) im Minutenfenster."""
    if end <= start:
        return None
    start_m = start.hour * 60 + start.minute
    end_m = end.hour * 60 + end.minute
    if end.date() != start.date():
        # Nur Fenster innerhalb eines Kalendertags.
        return None
    vals: List[float] = []
    for sample in samples:
        try:
            minute = int(float(sample.get("m")))
        except (TypeError, ValueError):
            continue
        if minute < start_m or minute >= end_m:
            continue
        try:
            betrieb = float(sample.get("betrieb") or 0.0)
        except (TypeError, ValueError):
            continue
        try:
            miner = float(sample.get("miner_kw") or 0.0)
        except (TypeError, ValueError):
            miner = 0.0
        vals.append(max(0.0, betrieb - miner))
    if not vals:
        return None
    return sum(vals) / len(vals)


def safety_step_kw(deficit_kw: float, divisor: float) -> float:
    """Defizit / Teiler. Positiv = mehr Zukauf, negativ = weniger."""
    div = normalize_safety_divisor(divisor)
    return float(deficit_kw) / div


def apply_safety_correction(
    prev: Optional[Dict[str, Any]],
    *,
    enabled: bool,
    interval_minutes: int,
    divisor: float,
    now: datetime,
    actual_kw: Optional[float],
    history_kw: Optional[float],
    window_start: datetime,
    window_end: datetime,
    recommended_kw: Optional[float],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Kumulative Korrektur aus dem letzten abgeschlossenen Takt.

    Der normale Dauer-Zukauf bleibt unverändert. Rückgabe:
    state-Dict und Report-Feld mit Zuschlag und empfohlenem Zukauf inkl. Sicherheit.
    Kein oberer Deckel. Der Gesamt-Soll darf unter den normalen Wert fallen.
    """
    state = dict(_empty_safety_state())
    if isinstance(prev, dict):
        for key in state:
            if key in prev:
                state[key] = prev[key]
    try:
        cumulative = float(state.get("cumulative_kw") or 0.0)
    except (TypeError, ValueError):
        cumulative = 0.0
    interval = normalize_safety_interval_minutes(interval_minutes)
    div = normalize_safety_divisor(divisor)
    applied = False
    deficit: Optional[float] = None
    step: Optional[float] = None
    if enabled and actual_kw is not None and history_kw is not None:
        end_stamp = window_end.isoformat(timespec="seconds")
        if state.get("last_window_end") != end_stamp:
            deficit = float(actual_kw) - float(history_kw)
            step = safety_step_kw(deficit, div)
            cumulative = cumulative + step
            state["cumulative_kw"] = round(cumulative, 6)
            state["last_window_end"] = end_stamp
            state["last_actual_kw"] = round(float(actual_kw), 4)
            state["last_history_kw"] = round(float(history_kw), 4)
            state["last_deficit_kw"] = round(deficit, 4)
            state["last_step_kw"] = round(step, 6)
            state["updated_at"] = now.isoformat(timespec="seconds")
            applied = True
    surcharge = round(float(state.get("cumulative_kw") or 0.0), 4)
    safety_kw: Optional[float] = None
    if recommended_kw is not None:
        if enabled:
            # Keine Untergrenze am normalen Soll, kein oberer Deckel.
            safety_kw = round(float(recommended_kw) + surcharge, 3)
        else:
            safety_kw = round(float(recommended_kw), 3)
    report = {
        "enabled": bool(enabled),
        "interval_minutes": interval,
        "divisor": div,
        "window_start": window_start.isoformat(timespec="seconds"),
        "window_end": window_end.isoformat(timespec="seconds"),
        "actual_kw": None if actual_kw is None else round(float(actual_kw), 4),
        "history_kw": None if history_kw is None else round(float(history_kw), 4),
        "deficit_kw": None if deficit is None else round(deficit, 4),
        "step_kw": None if step is None else round(step, 6),
        "applied": applied,
        "surcharge_kw": surcharge,
        "recommended_kw": None if recommended_kw is None else round(float(recommended_kw), 3),
        "safety_recommended_kw": safety_kw,
        "doc": (
            "Sicherheitszuschlag: Am Ende jedes frei einstellbaren Takts (Minuten oder Stunden) "
            "wird der Ist-Verbrauch des Fensters mit der Historie verglichen. "
            "Defizit = Ist − Historie (kW). Zuschlag je Takt = Defizit / Teiler "
            f"(Standard Teiler {SAFETY_DIVISOR_DEFAULT:.0f}). Die Zuschläge summieren sich; "
            "Unterverbrauch senkt den Zuschlag wieder. Getrennt vom normalen Dauer-Zukauf, "
            "ohne oberen Deckel und ohne Untergrenze am normalen Soll."
        ),
    }
    return state, report


def _today_hourly_from_days(
    days: Sequence[Dict[str, Any]],
    today: date,
) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * HOURS
    for day in days:
        if str(day.get("date") or "")[:10] != today.isoformat():
            continue
        raw = day.get("today_hourly_actual")
        if not isinstance(raw, list):
            break
        for hour, value in enumerate(raw[:HOURS]):
            if value is None:
                out[hour] = None
            else:
                try:
                    out[hour] = round(float(value), 4)
                except (TypeError, ValueError):
                    out[hour] = None
        break
    return out


def _safety_actual_and_history(
    *,
    base_dir: str,
    days: Sequence[Dict[str, Any]],
    today: date,
    interval_minutes: int,
    window_start: datetime,
    window_end: datetime,
) -> Tuple[Optional[float], Optional[float]]:
    """Ist und Historie für das abgeschlossene Fenster."""
    history = history_profile_hourly(days, today)
    if window_start.date() != today or window_end.date() != today:
        # Tagesübergreifende Fenster brauchen Archiv-Ist; vorerst auslassen.
        return None, mean_kw_from_hourly(history, window_start, window_end)
    if interval_minutes <= 1:
        try:
            from energy_timeseries_24h import load_timeseries_state

            ts = load_timeseries_state(base_dir)
            samples = list(ts.get("samples") or [])
            if str(ts.get("date") or "")[:10] != today.isoformat():
                samples = []
        except Exception:
            samples = []
        actual = actual_kw_from_timeseries(samples, window_start, window_end)
        # Historie für die Minute: Stundenmittel der Historie dieser Uhrzeit.
        hist_hour_start = window_start.replace(minute=0, second=0, microsecond=0)
        hist_hour_end = hist_hour_start + timedelta(hours=1)
        history_kw = mean_kw_from_hourly(history, hist_hour_start, hist_hour_end)
        return actual, history_kw
    today_hourly = _today_hourly_from_days(days, today)
    return (
        mean_kw_from_hourly(today_hourly, window_start, window_end),
        mean_kw_from_hourly(history, window_start, window_end),
    )


def get_report(base_dir: str) -> Dict[str, Any]:
    path = _state_path(base_dir)
    today = date.today()
    with _lock:
        state = _load_state(path)
        modes = {
            str(k): v
            for k, v in (state.get("assumptions") or {}).items()
            if v in MODES
        }
        miners, algo_on = _miner_inputs(base_dir)
        days, eff = load_days(base_dir, today)
        targets = dict(state.get("targets") or default_targets())
        weather_meta, weather_cache = fetch_week_weather(state, today)
        state["weather_cache"] = weather_cache
        # Vorläufige Historien-Rechnung ohne Bumps, nur für Base-raw.
        prelim = build_report_from_parts(
            days,
            miners,
            modes,
            efficiency=eff,
            today=today,
            prev=state.get("recommendation") or {},
            algo_enabled=algo_on,
            targets=targets,
        )
        base_raw = prelim.get("base_raw_kw")
        if base_raw is None:
            base_raw = prelim.get("raw_kw")
        score = _f(weather_meta.get("worsening_score"))
        weather_bump = weather_bump_from_score(
            base_raw,
            score,
            bool(targets.get("weather_adjust_enabled", True)),
        )
        current_soc = _live_soc_percent()
        storage = _storage_kwh()
        soc_extra, soc_live = soc_hold_extra_kw(
            targets,
            efficiency=eff,
            current_soc=current_soc,
            storage_kwh=storage,
        )
        report = build_report_from_parts(
            days,
            miners,
            modes,
            efficiency=eff,
            today=today,
            prev=state.get("recommendation") or {},
            algo_enabled=algo_on,
            weather_bump_kw=weather_bump,
            soc_hold_kw=soc_extra,
            weather_meta=weather_meta,
            targets=targets,
            soc_live=soc_live,
        )
        state["assumptions"] = report.pop("_modes")
        state["recommendation"] = report.pop("_locks")
        archive = merge_base_archive(state.get("base_archive"), report.get("base_history"))
        state["base_archive"] = archive
        report["base_history"] = archive
        report.update(describe_history(archive, today))
        # Angezeigter Dauer-Zukauf folgt dem frischen Soll. Unter 0,05 kW keine
        # Änderung. Ein bestätigter Abstand ist in wenigen Minuten beim neuen Soll.
        # Deckt der heutige Rest die Last, zieht der PV-Pfad den Soll sofort auf den
        # neuen Zielwert.
        # weekly/daily ist die alte Rest-Sperre. Ins BMS geht new_risk_kw, der Rest der letzten Tage.
        prev_forward = (
            state.get("forward_purchase")
            if isinstance(state.get("forward_purchase"), dict)
            else {}
        )
        now_plan = datetime.now()
        day_plan, plan_soc, hours_plan = resolve_day_plan(
            state, today, now_plan, current_soc
        )
        state["day_plan"] = day_plan
        report["day_plan"] = day_plan
        forward = _forward_for_report(
            days,
            today,
            current_soc,
            storage,
            prev_forward,
            base_dir,
            plan_soc_percent=plan_soc,
            hours_until_plan=hours_plan,
            pv_estimate_mode=targets.get("pv_estimate_mode"),
            rest_controls=targets,
            anomaly_latch=state.get("pv_anomaly")
            if isinstance(state.get("pv_anomaly"), dict)
            else None,
        )
        if isinstance(forward.get("anomaly"), dict):
            state["pv_anomaly"] = forward["anomaly"]
            report["pv_anomaly"] = forward["anomaly"]
        if (
            forward.get("kw") is None
            and not forward.get("parts")
            and prev_forward.get("kw") is not None
        ):
            report["recommended_kw"] = prev_forward.get("kw")
            state["recommended_kw"] = prev_forward.get("kw")
            report["recommended_short"] = bool(prev_forward.get("short"))
            report["recommended_parts"] = dict(prev_forward.get("parts") or {})
        else:
            lock = forward.get("lock") or {}
            parts = dict(forward.get("parts") or {})
            parts["days_used"] = forward.get("days_used")
            parts["updated_at"] = lock.get("updated_at")
            state["forward_purchase"] = {
                "kw": lock.get("kw"),
                "updated_at": lock.get("updated_at"),
                "raw_kw": lock.get("raw_kw"),
                "floor_kw": lock.get("floor_kw"),
                "floored": bool(lock.get("floored")),
                "short": bool(forward.get("short")),
                "parts": parts,
                "days_used": forward.get("days_used"),
            }
            report["recommended_kw"] = lock.get("kw")
            state["recommended_kw"] = lock.get("kw")
            report["recommended_short"] = bool(forward.get("short"))
            report["recommended_parts"] = parts
        if report.get("recommended_kw") is not None:
            shown_parts = report.get("recommended_parts")
            if not isinstance(shown_parts, dict):
                shown_parts = {}
            algo_txt = shown_parts.get("algo_today_kwh")
            if algo_txt is None and isinstance(forward.get("parts"), dict):
                algo_txt = forward["parts"].get("algo_today_kwh")
            algo_note = (
                f"Ausgewiesene Tagesproduktion = {algo_txt} kWh (wie Hauptsteuerung pv_yield_today_kwh). "
                if algo_txt is not None
                else "Ausgewiesene Tagesproduktion = pv_yield_today_kwh der Hauptsteuerung. "
            )
            report["formula"] = (
                "Empfohlener Zukauf: Last aus den letzten 48 Stunden, dem gleichen Wochentag "
                "und dem 7-Tage-Mittel, mal base_load_scale. "
                + algo_note
                + "Intern für den Zukauf: Horizonte-Gutschrift aus Rest heute plus 0,6×morgen und 0,4×übermorgen, "
                "mal forecast_trust, gedeckelt bei der Last (nicht die ausgewiesene Tagesproduktion). "
                "Nachts Last/24 ohne PV. Tags (Last minus interne Mischung "
                "minus Speicher über dem Pufferband) / 24. "
                "Schon erzeugte kWh von heute stecken nicht noch einmal in der Gutschrift. "
                "Liegt das Ist hinter der Prognose der vergangenen Stunden, erhöht dieser "
                "Fehlbetrag den Tag-Zukauf und zählt nicht als zusätzliche PV. "
                "Keine Mitternachts-Erholung auf den Morgen-SoC. Der Rest der letzten Tage "
                "nutzt den geglätteten Zukauf plus einen linearen Wetterpuffer bis zum "
                "gleitenden SoC-Soll (schönes Wetter: 0, schlechtes Wetter: bis zum "
                "einstellbaren Deckel rest_weather_buffer_max_kw, gedeckelt am Soll). "
                "Nahe am maximalen SoC ist der Tagwert 0. "
                "Abweichungen unter 0,05 kW bleiben liegen. Ein Zielwert, der zum ersten Mal "
                "auftaucht, nimmt nur einen Teil der Lücke mit. Liegt derselbe Soll schon an, "
                "hängt die Anzeige hinter dem frischen Wert oder liegt der Speicher unter dem "
                "Mindest-SoC, ist der angezeigte Zukauf in wenigen Minuten beim neuen Soll. "
                "Der Schritt ist ein Anteil der Lücke und nicht auf 0,10 kW gedeckelt. "
                "Deckt der heutige Rest die Last, fällt der "
                "Soll auf 0 plus den Band-Aufschlag, ohne auf dem alten hohen Wert stehen zu bleiben. "
                "Normal bis 1,2 kW, bei hoher 48-Stunden-Last bis 1,5 kW. "
                "Ins BMS geht nicht dieser Zukauf, sondern der Rest der letzten Tage. "
                "Zusätzlich: Sicherheitszuschlag mit frei einstellbarem Takt (Minuten oder Stunden, "
                "intern in Minuten) und Teiler (Standard 24). Ist minus Historie ergibt das Defizit; Defizit/Teiler "
                "wird kumuliert. Das Feld Empfohlener Zukauf mit Sicherheitsalgorithmus ist "
                "getrennt vom normalen Dauer-Zukauf, ohne oberen Deckel und ohne Untergrenze "
                "am normalen Soll."
            )
        # Sicherheitsalgorithmus obendrauf: ändert recommended_kw / Glättung nicht.
        safety_now = datetime.now()
        safety_interval = normalize_safety_interval_minutes(
            targets.get("safety_interval_minutes")
        )
        safety_divisor = normalize_safety_divisor(targets.get("safety_divisor"))
        win_start, win_end = last_closed_safety_window(safety_now, safety_interval)
        actual_kw, history_kw = _safety_actual_and_history(
            base_dir=base_dir,
            days=days,
            today=today,
            interval_minutes=safety_interval,
            window_start=win_start,
            window_end=win_end,
        )
        safety_state, safety_report = apply_safety_correction(
            state.get("safety") if isinstance(state.get("safety"), dict) else {},
            enabled=bool(targets.get("safety_enabled", True)),
            interval_minutes=safety_interval,
            divisor=safety_divisor,
            now=safety_now,
            actual_kw=actual_kw,
            history_kw=history_kw,
            window_start=win_start,
            window_end=win_end,
            recommended_kw=report.get("recommended_kw"),
        )
        state["safety"] = safety_state
        report["safety"] = safety_report
        report["safety_recommended_kw"] = safety_report.get("safety_recommended_kw")
        report["safety_surcharge_kw"] = safety_report.get("surcharge_kw")
        # recommended_kw bleibt die Anzeige Empfohlener Zukauf. Das BMS liest ihn nicht.
        parts_now = report.get("recommended_parts") if isinstance(report.get("recommended_parts"), dict) else {}
        mehrbedarf_kw = None
        override_kw = None
        try:
            from telegram_energy import load_mehrbedarf_record

            record = load_mehrbedarf_record(base_dir)
            mehrbedarf_kw = record.get("kw")
            override_kw = record.get("override_kw")
        except Exception:
            mehrbedarf_kw = None
            override_kw = None
        base_raw = parts_now.get("safety_base_kw")
        coverage_kwh = None if base_raw is None else float(base_raw) * HOURS
        base_kw, deviation_kw, day_share = apply_mehrbedarf_to_safety_fields(
            base_raw,
            safety_report.get("surcharge_kw"),
            mehrbedarf_kw,
            override_kw=override_kw,
            coverage_kwh=coverage_kwh,
            early_purchase_kw=parts_now.get("plan_recovery_kw") or 0.0,
            now=safety_now,
        )
        report["safety_base_kw"] = base_kw
        report["safety_deviation_kw"] = deviation_kw
        # Die Rest-Regler ändern recommended_kw nicht. new_risk_kw ist der BMS-Wert.
        report["new_risk_kw"] = parts_now.get("new_risk_kw") if isinstance(parts_now, dict) else None
        state["new_risk_kw"] = report["new_risk_kw"]
        report["mehrbedarf_morgen_kw"] = mehrbedarf_kw
        report["mehrbedarf_override_kw"] = override_kw
        report["mehrbedarf_day_kw"] = day_share
        _save_state(path, state)
        return report


def save_assumptions(base_dir: str, modes: Dict[str, Any]) -> Dict[str, Any]:
    miners, _algo = _miner_inputs(base_dir)
    allowed = {str(m.get("ip")) for m in miners}
    clean: Dict[str, str] = {}
    for ip, mode in (modes or {}).items():
        ip_s = str(ip)
        if ip_s not in allowed:
            continue
        if mode not in MODES:
            raise ValueError("Unbekannter Betrieb")
        clean[ip_s] = str(mode)
    path = _state_path(base_dir)
    with _lock:
        state = _load_state(path)
        merged = {
            str(k): v
            for k, v in (state.get("assumptions") or {}).items()
            if v in MODES and str(k) in allowed
        }
        merged.update(clean)
        state["assumptions"] = merged
        _save_state(path, state)
    return get_report(base_dir)


def save_targets(base_dir: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    path = _state_path(base_dir)
    with _lock:
        state = _load_state(path)
        targets = dict(state.get("targets") or default_targets())
        if "soc_hold_enabled" in updates:
            targets["soc_hold_enabled"] = bool(updates["soc_hold_enabled"])
        if "weather_adjust_enabled" in updates:
            targets["weather_adjust_enabled"] = bool(updates["weather_adjust_enabled"])
        if "safety_enabled" in updates:
            targets["safety_enabled"] = bool(updates["safety_enabled"])
        if "soc_hold_percent" in updates:
            try:
                targets["soc_hold_percent"] = max(1.0, min(95.0, float(updates["soc_hold_percent"])))
            except (TypeError, ValueError):
                raise ValueError("Ungültiges Speicherziel")
        if "soc_hold_horizon_hours" in updates:
            try:
                horizon = int(updates["soc_hold_horizon_hours"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiges Zeitfenster")
            if horizon not in SOC_HOLD_HORIZONS:
                raise ValueError("Zeitfenster muss 24 oder 48 Stunden sein")
            targets["soc_hold_horizon_hours"] = horizon
        if "safety_interval_minutes" in updates or "safety_interval_value" in updates:
            if "safety_interval_value" in updates:
                interval = safety_interval_minutes_from_input(
                    updates.get("safety_interval_value"),
                    updates.get("safety_interval_unit", "minutes"),
                )
            else:
                try:
                    interval = int(round(float(updates["safety_interval_minutes"])))
                except (TypeError, ValueError):
                    raise ValueError("Ungültiger Sicherheitstakt")
                if (
                    interval < SAFETY_INTERVAL_MIN_MINUTES
                    or interval > SAFETY_INTERVAL_MAX_MINUTES
                ):
                    raise ValueError(
                        f"Sicherheitstakt muss zwischen {SAFETY_INTERVAL_MIN_MINUTES} "
                        f"und {SAFETY_INTERVAL_MAX_MINUTES} Minuten liegen"
                    )
            targets["safety_interval_minutes"] = interval
        if "safety_divisor" in updates:
            try:
                divisor = float(updates["safety_divisor"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiger Sicherheitsteiler")
            if divisor < SAFETY_DIVISOR_MIN or divisor > SAFETY_DIVISOR_MAX:
                raise ValueError(
                    f"Sicherheitsteiler muss zwischen {SAFETY_DIVISOR_MIN:g} und "
                    f"{SAFETY_DIVISOR_MAX:g} liegen"
                )
            targets["safety_divisor"] = divisor
        targets.pop("pv_estimate_mode", None)
        if "purchase_min_soc_percent" in updates:
            chosen = normalize_purchase_min_soc(updates.get("purchase_min_soc_percent"))
            if chosen is None:
                raise ValueError("Ungültiger Mindest-SoC für den Zukauf")
            targets["purchase_min_soc_percent"] = chosen
        if "rest_soc_setpoint_percent" in updates:
            try:
                float(updates["rest_soc_setpoint_percent"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiger Speicher-Sollwert")
            targets["rest_soc_setpoint_percent"] = normalize_rest_soc_setpoint(
                updates["rest_soc_setpoint_percent"]
            )
        if "rest_bv_risk_tomorrow_percent" in updates:
            try:
                float(updates["rest_bv_risk_tomorrow_percent"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiges BV-Risiko morgen")
            targets["rest_bv_risk_tomorrow_percent"] = normalize_rest_bv_risk(
                updates["rest_bv_risk_tomorrow_percent"]
            )
        if "rest_bv_risk_day_after_percent" in updates:
            try:
                float(updates["rest_bv_risk_day_after_percent"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiges BV-Risiko übermorgen")
            targets["rest_bv_risk_day_after_percent"] = normalize_rest_bv_risk(
                updates["rest_bv_risk_day_after_percent"]
            )
        if "rest_total_risk_percent" in updates:
            try:
                float(updates["rest_total_risk_percent"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiges Gesamtrisiko")
            targets["rest_total_risk_percent"] = normalize_rest_total_risk(
                updates["rest_total_risk_percent"]
            )
        if "rest_weather_buffer_max_kw" in updates:
            try:
                float(updates["rest_weather_buffer_max_kw"])
            except (TypeError, ValueError):
                raise ValueError("Ungültiger Wetterpuffer-Deckel")
            targets["rest_weather_buffer_max_kw"] = normalize_rest_weather_buffer_max_kw(
                updates["rest_weather_buffer_max_kw"]
            )
        state["targets"] = targets
        _save_state(path, state)
    return get_report(base_dir)


def recommended_import_kw(base_dir: str) -> Optional[float]:
    """Gespeicherter Rest der letzten Tage in kW, ohne neue Rechnung.

    Das BMS-Register liest new_risk_kw. Die Karte Empfohlener Zukauf
    (recommended_kw) bleibt nur die Anzeige.
    """
    path = _state_path(base_dir)
    with _lock:
        raw = _load_state(path).get("new_risk_kw")
    try:
        if raw is None:
            return None
        return round(max(0.0, float(raw)), 3)
    except (TypeError, ValueError):
        return None


def tick(base_dir: str) -> None:
    try:
        get_report(base_dir)
    except Exception:
        pass
