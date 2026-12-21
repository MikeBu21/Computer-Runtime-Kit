#!/usr/bin/env python3
"""24h-Zeitreihe für Liniendiagramm – 1 Messpunkt pro Minute, Reset täglich."""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from miner_flow_data import build_flow_response

from energy_stats_24h import (
    _battery_entladung_kw,
    _battery_ladung_kw,
    _flow_battery_power_kw,
    _parse_kw,
    _parse_kw_signed,
)

_lock = threading.Lock()
_last_good_state: Dict[str, Any] = {}
MORNING_BACKFILL_END_MINUTE = 635
SAMPLE_INTERVAL_SEC = 60
MINUTES_PER_DAY = 24 * 60
MAX_SAMPLES = MINUTES_PER_DAY + 5
# Abgeschlossene Tageskurven für Dashboard-Blättern (gestern, vorgestern, …).
MAX_DAY_ARCHIVES = 60
_last_record_monotonic = 0.0


def _path(base_dir: str) -> Path:
    try:
        from ram_cache import timeseries_path

        return timeseries_path(base_dir, "energy_timeseries_24h.json")
    except Exception:
        return Path(base_dir) / "energy_monitor" / "energy_timeseries_24h.json"


def _archive_dir(base_dir: str) -> Path:
    return Path(base_dir) / "energy_monitor" / "energy_timeseries_days"


def _day_archive_path(base_dir: str, day: str) -> Path:
    return _archive_dir(base_dir) / f"{day}.json"


class TimeseriesReadError(RuntimeError):
    """Die Verlaufsdatei ist da, aber unlesbar. Nicht durch eine leere Datei ersetzen."""


@contextmanager
def timeseries_file_lock(base_dir: str):
    """Prozessübergreifende Sperre für energy_timeseries_24h.json."""
    path = _path(base_dir)
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def load_timeseries_state(base_dir: str) -> Dict[str, Any]:
    """
    Roh-Zustand der 24h-Zeitreihe für Steuerungsalgorithmus / Verbrauchshistorie.

    Liefert {"date": "YYYY-MM-DD", "samples": [...]} ohne Tages-Reset zu erzwingen,
    damit Aufrufer (Archivierung, Ist-Verbrauch) Datum selbst prüfen können.
    """
    path = _path(base_dir)
    if not path.is_file():
        return {"date": "", "samples": []}
    try:
        with _lock:
            state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return {"date": "", "samples": []}
        samples = state.get("samples") or []
        if not isinstance(samples, list):
            samples = []
        return {
            "date": str(state.get("date") or ""),
            "samples": samples,
        }
    except Exception as exc:
        raise TimeseriesReadError(f"energy_timeseries_24h.json unlesbar: {exc}") from exc


def _empty_state(today: str) -> Dict[str, Any]:
    return {"date": today, "samples": []}


def _minutes_since_midnight(now: datetime) -> float:
    return now.hour * 60.0 + now.minute + now.second / 60.0


def _minute_of_day(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _enline_kw_from_files(base_dir: str, json_key: str, txt_names: list) -> float:
    """Direkt aus Enline-*.txt / JSON (ohne berechnete flow-Felder)."""
    try:
        from ram_cache import is_enabled, read_json, read_text

        if is_enabled():
            for name in txt_names:
                raw = read_text(base_dir, name, scope="energy_monitor")
                if raw:
                    return _parse_kw(raw)
            data = read_json(base_dir, "enline_values.json", scope="energy_monitor")
            if isinstance(data, dict):
                values = data.get("values_kw") or data
                v = values.get(json_key)
                if v is not None and v != "":
                    return _parse_kw(str(v))
            return 0.0
    except Exception:
        pass
    em = Path(base_dir) / "energy_monitor"
    for name in txt_names:
        path = em / name
        if path.is_file():
            try:
                return _parse_kw(path.read_text(encoding="utf-8").strip())
            except Exception:
                pass
    json_path = em / "enline_values.json"
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            values = data.get("values_kw") or data
            v = values.get(json_key)
            if v is not None and v != "":
                return _parse_kw(str(v))
        except Exception:
            pass
    return 0.0


def _trim_day_archives(base_dir: str, keep: int = MAX_DAY_ARCHIVES) -> None:
    folder = _archive_dir(base_dir)
    if not folder.is_dir():
        return
    files = sorted(folder.glob("????-??-??.json"))
    if len(files) <= keep:
        return
    for path in files[: max(0, len(files) - keep)]:
        try:
            path.unlink()
        except OSError:
            pass


def archive_timeseries_day(
    base_dir: str,
    day: str,
    samples: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Speichert eine abgeschlossene Tageskurve. Vorhandene Dateien bleiben unangetastet."""
    day = str(day or "").strip()
    if not day or len(samples or []) < 2:
        return False
    today = date.today().isoformat()
    if day >= today:
        return False
    path = _day_archive_path(base_dir, day)
    if path.is_file():
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"date": day, "samples": list(samples or [])}, indent=0),
            encoding="utf-8",
        )
        _trim_day_archives(base_dir)
        return True
    except OSError:
        return False


def list_timeseries_dates(base_dir: str) -> List[str]:
    """Verfügbare Tage (Archiv + heute), aufsteigend."""
    today = date.today().isoformat()
    dates = {today}
    folder = _archive_dir(base_dir)
    if folder.is_dir():
        for path in folder.glob("????-??-??.json"):
            dates.add(path.stem)
    # Live-Datei zählt als heute, auch wenn noch leer.
    try:
        live = _path(base_dir)
        if live.is_file():
            raw = json.loads(live.read_text(encoding="utf-8"))
            day = str((raw or {}).get("date") or "")
            if day:
                dates.add(day)
    except Exception:
        pass
    return sorted(dates)


def _load_archived_day(base_dir: str, day: str) -> Optional[Dict[str, Any]]:
    path = _day_archive_path(base_dir, day)
    if not path.is_file():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(state, dict):
        return None
    samples = state.get("samples") or []
    if not isinstance(samples, list):
        samples = []
    return {"date": str(state.get("date") or day), "samples": samples}


def _load_state(path: Path, base_dir: Optional[str] = None) -> Dict[str, Any]:
    today = date.today().isoformat()
    if not path.is_file():
        return _empty_state(today)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        if _last_good_state.get("date") == today and _last_good_state.get("samples"):
            return {
                "date": today,
                "samples": list(_last_good_state.get("samples") or []),
                "read_error": str(exc),
            }
        raise TimeseriesReadError(f"energy_timeseries_24h.json unlesbar: {exc}") from exc
    if not isinstance(state, dict):
        raise TimeseriesReadError("energy_timeseries_24h.json ist kein Objekt")
    state.setdefault("samples", [])
    day = str(state.get("date") or "")
    if day and day != today:
        if base_dir:
            samples = state.get("samples") or []
            archive_timeseries_day(base_dir, day, samples)
            try:
                from control_algorithm.consumption_history import (
                    archive_day_from_timeseries,
                )

                archive_day_from_timeseries(base_dir, day, samples)
            except Exception:
                pass
        return _empty_state(today)
    if day != today:
        return _empty_state(today)
    return state


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=0), encoding="utf-8")
    tmp.replace(path)
    if state.get("date") and isinstance(state.get("samples"), list):
        _last_good_state["date"] = state.get("date")
        _last_good_state["samples"] = list(state.get("samples") or [])


def record_sample(base_dir: str, force: bool = False) -> None:
    """Speichert einen Punkt (kW / %), höchstens alle 60 Sekunden (1× pro Minute)."""
    global _last_record_monotonic
    now_mono = time.monotonic()
    if not force and now_mono - _last_record_monotonic < SAMPLE_INTERVAL_SEC - 0.5:
        return

    path = _path(base_dir)
    now = datetime.now()
    today = date.today().isoformat()
    battery_kw = _flow_battery_power_kw()

    flow = build_flow_response(
        base_dir, battery_soc_loader=None, battery_power_kw=battery_kw
    )
    flow["battery_power_kw"] = battery_kw

    soc_val: Optional[float] = None
    try:
        from dashboard_battery import load_battery_soc

        raw_soc = load_battery_soc()
        if raw_soc is not None:
            soc_val = float(str(raw_soc).replace("%", "").replace(",", ".").strip())
    except Exception:
        pass
    if soc_val is not None:
        flow["battery_soc"] = soc_val

    try:
        from miner_flow_data import apply_direct_role_alignment, direct_role_numbers

        apply_direct_role_alignment(flow)
        numbers = direct_role_numbers()
        if numbers and numbers.get("battery_kw") is not None:
            battery_kw = float(numbers["battery_kw"])
            flow["battery_power_kw"] = battery_kw
        if numbers and numbers.get("soc_percent") is not None:
            soc_val = float(numbers["soc_percent"])
            flow["battery_soc"] = soc_val
    except Exception:
        pass

    from dashboard_config import enabled_line_series, load_config as load_dash_config
    from dashboard_sources import resolve_source_value, _load_ha_snapshot

    dash_cfg = load_dash_config()
    snapshot = _load_ha_snapshot()
    point: Dict[str, Any] = {"m": _minute_of_day(now)}

    for series in enabled_line_series(dash_cfg):
        val = resolve_source_value(
            series.get("source", ""),
            flow=flow,
            snapshot=snapshot,
            battery_kw=battery_kw,
            battery_soc=soc_val,
        )
        if val is not None:
            point[series["id"]] = round(float(val), 2)

    # Legacy-Felder: Rollensummen inkl. Sensor-Vorzeichen (+/−), Fallback auf alte Keys
    from miner_flow_data import role_sum_if_present
    from solarman_sensors import finite_number

    role_sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else {}
    role_details = flow.get("role_details") if isinstance(flow.get("role_details"), list) else []
    pv = finite_number(flow.get("pv"))
    hydro = finite_number(flow.get("hydro"))
    erzeugung = role_sum_if_present(flow, "erzeugung")
    if erzeugung is None and (pv is not None or hydro is not None):
        erzeugung = (pv or 0.0) + (hydro or 0.0)
    if erzeugung is not None:
        point.setdefault("erzeugung", round(erzeugung, 2))
    netz = role_sum_if_present(flow, "netz")
    if netz is None:
        netz = finite_number(flow.get("grid"))
    if netz is not None:
        point.setdefault("netz", round(netz, 2))
    # Verbrauch = Rollenübersicht Verbraucher, inklusive der eingestellten Vorzeichen.
    verbrauch = role_sum_if_present(flow, "verbraucher")
    if verbrauch is not None:
        point["betrieb"] = round(verbrauch, 2)
    soc_held = finite_number(soc_val if soc_val is not None else flow.get("battery_soc"))
    if soc_held is not None:
        point.setdefault("soc", round(soc_held, 1))
    battery_held = finite_number(battery_kw if battery_kw is not None else flow.get("battery_power_kw"))
    if battery_held is not None:
        point["battery_kw"] = round(battery_held, 2)

    # Miner-Leistung für Steuerungsalgorithmus (Grundverbrauch = betrieb − miner_kw)
    try:
        from control_algorithm.config import load_config, load_miners, merge_devices_from_miners
        from control_algorithm.planner import miner_load_kw
        from dashboard_miner_status import load_miner_status_map

        cfg = load_config()
        devices = merge_devices_from_miners(cfg, load_miners())
        enabled = [d for d in devices if d.get("enabled")]
        point["miner_kw"] = round(miner_load_kw(enabled, load_miner_status_map()), 2)
    except Exception:
        point.setdefault("miner_kw", 0.0)

    with _lock:
        with timeseries_file_lock(base_dir):
            try:
                state = _load_state(path, base_dir)
            except TimeseriesReadError:
                return
            if state.get("read_error"):
                return
            if state.get("date") != today:
                state = _empty_state(today)
            samples: List[Dict[str, Any]] = state["samples"]
            replaced = False
            for i, s in enumerate(samples):
                if int(float(s.get("m", -1))) == point["m"]:
                    samples[i] = point
                    replaced = True
                    break
            if not replaced:
                samples.append(point)
                samples.sort(key=lambda x: int(float(x.get("m", 0))))
            if len(samples) > MAX_SAMPLES:
                samples = samples[-MAX_SAMPLES:]
            state["samples"] = samples
            state["date"] = today
            _save_state(path, state)
            _append_raw_load_minute(base_dir, int(point["m"]))

    try:
        from ram_cache import maybe_flush_timeseries

        maybe_flush_timeseries(base_dir)
    except Exception:
        pass

    _last_record_monotonic = now_mono


def maybe_record_sample(base_dir: str) -> None:
    try:
        backfill_missing_morning_minutes(base_dir)
    except Exception:
        pass
    record_sample(base_dir, force=False)


def _raw_load_path(base_dir: str) -> Path:
    return _path(base_dir).with_name("load_sensor_raw_24h.json")


def _sensor_kw(sample: Dict[str, Any], name: str) -> Optional[float]:
    for row in sample.get("sensors") or []:
        if not isinstance(row, dict) or str(row.get("name") or "") != name:
            continue
        if row.get("value") in (None, ""):
            return None
        try:
            number = float(row.get("value"))
        except (TypeError, ValueError):
            return None
        unit = str(row.get("unit") or "W").strip().upper()
        if unit == "W":
            return number / 1000.0
        return number
    return None


def _live_load_pair() -> Optional[tuple]:
    """Load UPS Power und Load Power in kW. Fehlt einer, gibt es keinen Summenwert."""
    try:
        from bms_handoff import last_direct

        sample = last_direct()
    except Exception:
        return None
    if not isinstance(sample, dict):
        return None
    ups = _sensor_kw(sample, "Load UPS Power")
    load = _sensor_kw(sample, "Load Power")
    if ups is None or load is None:
        return None
    return ups, load, ups + load


def _append_raw_load_minute(base_dir: str, minute: int) -> None:
    pair = _live_load_pair()
    if pair is None:
        return
    path = _raw_load_path(base_dir)
    today = date.today().isoformat()
    data = {"date": today, "minutes": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("date") == today:
                data = loaded
                data.setdefault("minutes", {})
        except Exception:
            return
    data["minutes"][str(int(minute))] = {
        "ups_kw": round(pair[0], 3),
        "load_kw": round(pair[1], 3),
        "verbrauch_kw": round(pair[2], 3),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=0), encoding="utf-8")
    tmp.replace(path)


def _read_json_file(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _samples_by_minute(state: Optional[Dict[str, Any]], today: str) -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    if not state or str(state.get("date") or "") != today:
        return out
    for sample in state.get("samples") or []:
        if not isinstance(sample, dict):
            continue
        try:
            minute = int(float(sample.get("m")))
        except (TypeError, ValueError):
            continue
        out[minute] = sample
    return out


def backfill_missing_morning_minutes(base_dir: str) -> Dict[str, Any]:
    """Füllt nur heute die fehlenden Minuten 0 bis 635 aus Rohdaten der beiden Lastsensoren.

    Vorhandene Minuten bleiben. Ohne beide Sensorwerte wird die Minute nicht erfunden.
    """
    today = date.today().isoformat()
    path = _path(base_dir)
    filled = 0
    with _lock:
        with timeseries_file_lock(base_dir):
            try:
                state = _load_state(path, base_dir)
            except TimeseriesReadError:
                return {"ok": False, "filled": 0, "error": "Zeitreihe unlesbar"}
            if str(state.get("date") or "") != today:
                return {"ok": True, "filled": 0}
            present = _samples_by_minute(state, today)
            missing = [
                minute
                for minute in range(0, MORNING_BACKFILL_END_MINUTE + 1)
                if minute not in present
            ]
            if not missing:
                return {"ok": True, "filled": 0}
            recovered: Dict[int, Dict[str, Any]] = {}
            sd_path = Path(base_dir) / "energy_monitor" / "energy_timeseries_24h.json"
            for candidate in (sd_path, path):
                other = _samples_by_minute(_read_json_file(candidate), today)
                for minute in missing:
                    if minute in other and minute not in recovered:
                        recovered[minute] = dict(other[minute])
            raw = _read_json_file(_raw_load_path(base_dir))
            raw_minutes = raw.get("minutes") if isinstance(raw, dict) and raw.get("date") == today else {}
            if not isinstance(raw_minutes, dict):
                raw_minutes = {}
            samples = list(state.get("samples") or [])
            for minute in missing:
                if minute in present:
                    continue
                point = recovered.get(minute)
                raw_row = raw_minutes.get(str(minute)) if isinstance(raw_minutes, dict) else None
                if point is None and isinstance(raw_row, dict):
                    ups = raw_row.get("ups_kw")
                    load = raw_row.get("load_kw")
                    if ups is None or load is None:
                        continue
                    total = float(ups) + float(load)
                    point = {
                        "m": minute,
                        "betrieb": round(total, 2),
                        "line_verbrauch": round(total, 2),
                        "backfilled": True,
                    }
                if point is None:
                    continue
                point = dict(point)
                point["m"] = minute
                samples.append(point)
                filled += 1
            if filled:
                samples.sort(key=lambda row: int(float(row.get("m", 0))))
                state["samples"] = samples
                state["date"] = today
                _save_state(path, state)
    if filled:
        try:
            from ram_cache import flush_timeseries_to_sd

            flush_timeseries_to_sd(base_dir)
        except Exception:
            pass
    return {"ok": True, "filled": filled}


def _bucket_by_minute(samples: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    buckets: Dict[int, Dict[str, Any]] = {}
    for s in samples:
        m = int(float(s.get("m", -1)))
        if 0 <= m < MINUTES_PER_DAY:
            buckets[m] = s
    return buckets


def _build_timeseries_payload(
    state: Dict[str, Any],
    *,
    series_cfg: List[Dict[str, Any]],
    end_m: int,
    now_m: int,
    is_today: bool,
    available_dates: List[str],
) -> Dict[str, Any]:
    buckets = _bucket_by_minute(state.get("samples", []))
    end_m = max(0, min(int(end_m), MINUTES_PER_DAY - 1))

    labels: List[str] = []
    minutes: List[int] = []
    series_data: Dict[str, List[Optional[float]]] = {s["id"]: [] for s in series_cfg}
    netz: List[Optional[float]] = []
    erzeugung: List[Optional[float]] = []
    betrieb: List[Optional[float]] = []
    soc: List[Optional[float]] = []

    for minute in range(0, end_m + 1):
        h = minute // 60
        mi = minute % 60
        labels.append(f"{h:02d}:{mi:02d}")
        minutes.append(minute)
        s = buckets.get(minute)
        if s:
            for ser in series_cfg:
                v = s.get(ser["id"])
                if v is None or v == "":
                    # Archiv/Legacy: konfigurierte line_* oft als Basisname gespeichert.
                    sid = str(ser["id"] or "")
                    if sid.startswith("line_"):
                        v = s.get(sid[5:])
                series_data[ser["id"]].append(
                    float(v) if v is not None and v != "" else None
                )
            for key, arr in (
                ("netz", netz),
                ("erzeugung", erzeugung),
                ("betrieb", betrieb),
                ("soc", soc),
            ):
                v = s.get(key)
                if v is None or v == "":
                    v = s.get("line_" + key) if key != "betrieb" else s.get("line_verbrauch")
                arr.append(float(v) if v is not None and v != "" else None)
        else:
            for ser in series_cfg:
                series_data[ser["id"]].append(None)
            netz.append(None)
            erzeugung.append(None)
            betrieb.append(None)
            soc.append(None)

    series_out = []
    for ser in series_cfg:
        series_out.append(
            {
                "id": ser["id"],
                "label": ser.get("label"),
                "managed": ser.get("managed") or "",
                "role": ser.get("role") or "",
                "color": ser.get("color"),
                "fill": bool(ser.get("fill")),
                "y_axis": ser.get("y_axis", "kw"),
                "data": series_data.get(ser["id"], []),
            }
        )

    day = str(state.get("date") or "")
    prev_date = None
    next_date = None
    if day and available_dates:
        try:
            idx = available_dates.index(day)
        except ValueError:
            idx = -1
        if idx > 0:
            prev_date = available_dates[idx - 1]
        if 0 <= idx < len(available_dates) - 1:
            next_date = available_dates[idx + 1]

    return {
        "date": day,
        "is_today": bool(is_today),
        "prev_date": prev_date,
        "next_date": next_date,
        "available_dates": available_dates,
        "unit_kw": "kW",
        "unit_soc": "%",
        "now_minutes": now_m if is_today else end_m,
        "sample_interval_sec": SAMPLE_INTERVAL_SEC,
        "labels": labels,
        "minutes": minutes,
        "series": series_out,
        "netz": netz,
        "erzeugung": erzeugung,
        "betrieb": betrieb,
        "soc": soc,
    }


def _with_live_minute(
    state: Dict[str, Any],
    now_m: int,
    series_cfg: List[Dict[str, Any]],
    base_dir: str = "",
) -> Dict[str, Any]:
    """Setzt nur die aktuelle Minute in der Antwort auf die direkte Lesung.

    Gespeicherte frühere Minuten und Archivtage bleiben unverändert.
    Die Kopie wird nicht zurück in die Tagesdatei geschrieben.
    """
    try:
        from miner_flow_data import direct_role_numbers

        numbers = direct_role_numbers()
    except Exception:
        numbers = None
    if not numbers:
        return state
    samples = [dict(row) for row in (state.get("samples") or []) if isinstance(row, dict)]
    point: Optional[Dict[str, Any]] = None
    for row in samples:
        try:
            minute = int(float(row.get("m", -1)))
        except (TypeError, ValueError):
            continue
        if minute == int(now_m):
            point = row
            break
    if point is None:
        point = {"m": int(now_m)}
        samples.append(point)

    def put(key: str, value: Any, digits: int) -> None:
        if value is None:
            return
        point[key] = round(float(value), digits)

    put("erzeugung", numbers.get("pv_kw"), 2)
    put("netz", numbers.get("grid_kw"), 2)
    role_verbrauch = None
    try:
        from miner_flow_data import apply_direct_role_alignment, build_flow_response, role_sum_if_present

        live_flow = build_flow_response(base_dir, battery_soc_loader=None, battery_power_kw=None)
        apply_direct_role_alignment(live_flow)
        role_verbrauch = role_sum_if_present(live_flow, "verbraucher")
    except Exception:
        role_verbrauch = None
    put("betrieb", role_verbrauch, 2)
    put("soc", numbers.get("soc_percent"), 1)
    put("battery_kw", numbers.get("battery_kw"), 2)
    for series in series_cfg or []:
        source = str(series.get("source") or "")
        series_id = series.get("id")
        if not series_id:
            continue
        if source in ("field.pv", "computed.erzeugung", "flow.pv"):
            put(str(series_id), numbers.get("pv_kw"), 2)
        elif source in ("field.kelag", "flow.grid"):
            put(str(series_id), numbers.get("grid_kw"), 2)
        elif source in ("field.wohnhaus", "flow.haus"):
            put(str(series_id), numbers.get("house_kw"), 2)
        elif source == "flow.verbrauch_gesamt":
            from dashboard_sources import resolve_source_value

            put(str(series_id), resolve_source_value(source, flow={}), 2)
        elif source in ("flow.battery_soc", "field.battery_soc"):
            put(str(series_id), numbers.get("soc_percent"), 1)
        elif source in ("flow.battery_power", "field.battery_power"):
            put(str(series_id), numbers.get("battery_kw"), 2)
        elif source == "computed.grid_bezug" and numbers.get("grid_kw") is not None:
            put(str(series_id), max(0.0, float(numbers["grid_kw"])), 2)
        elif source == "computed.grid_verkauf" and numbers.get("grid_kw") is not None:
            put(str(series_id), max(0.0, -float(numbers["grid_kw"])), 2)
        elif source == "computed.battery_ladung" and numbers.get("battery_kw") is not None:
            power = float(numbers["battery_kw"])
            put(str(series_id), power if power > 0.1 else 0.0, 2)
        elif source == "computed.battery_entladung" and numbers.get("battery_kw") is not None:
            power = float(numbers["battery_kw"])
            put(str(series_id), abs(power) if power < -0.1 else 0.0, 2)
    copied = dict(state)
    copied["samples"] = samples
    return copied


def get_timeseries_24h(base_dir: str, day: Optional[str] = None) -> Dict[str, Any]:
    """Liefert Tageskurve (heute live, ältere Tage aus dem Archiv), 1 Punkt/Minute."""
    from dashboard_config import enabled_line_series, load_config as load_dash_config

    path = _path(base_dir)
    now = datetime.now()
    today = date.today().isoformat()
    now_m = int(_minutes_since_midnight(now))
    wanted = str(day or "").strip() or today

    with _lock:
        live = _load_state(path, base_dir)

    dash_cfg = load_dash_config()
    series_cfg = enabled_line_series(dash_cfg)
    available = list_timeseries_dates(base_dir)
    if today not in available:
        available = sorted(set(available) | {today})

    if wanted == today or wanted == str(live.get("date") or ""):
        state = live if str(live.get("date") or "") == today else _empty_state(today)
        if str(state.get("date") or "") == today:
            state = _with_live_minute(state, now_m, series_cfg, base_dir)
        end_m = min(now_m, MINUTES_PER_DAY - 1)
        return _build_timeseries_payload(
            state,
            series_cfg=series_cfg,
            end_m=end_m,
            now_m=now_m,
            is_today=True,
            available_dates=available,
        )

    archived = _load_archived_day(base_dir, wanted)
    if archived is None:
        # Unbekanntes Datum: auf heute fallen und Navigation mitliefern.
        state = live if str(live.get("date") or "") == today else _empty_state(today)
        if str(state.get("date") or "") == today:
            state = _with_live_minute(state, now_m, series_cfg, base_dir)
        end_m = min(now_m, MINUTES_PER_DAY - 1)
        payload = _build_timeseries_payload(
            state,
            series_cfg=series_cfg,
            end_m=end_m,
            now_m=now_m,
            is_today=True,
            available_dates=available,
        )
        payload["requested_date"] = wanted
        payload["date_missing"] = True
        return payload

    buckets = _bucket_by_minute(archived.get("samples") or [])
    end_m = max(buckets.keys()) if buckets else (MINUTES_PER_DAY - 1)
    end_m = min(max(end_m, 0), MINUTES_PER_DAY - 1)
    if wanted not in available:
        available = sorted(set(available) | {wanted})
    return _build_timeseries_payload(
        archived,
        series_cfg=series_cfg,
        end_m=end_m,
        now_m=now_m,
        is_today=False,
        available_dates=available,
    )
