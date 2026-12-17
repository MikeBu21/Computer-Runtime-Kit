#!/usr/bin/env python3
"""
Stromfluss-Daten für Dashboard.

Anzeige-Werte kommen nur aus den zugeordneten Home-Assistant-Sensoren
(ha_entity_mapping + HA-Snapshot). Dateien unter energy_monitor/ sind lediglich
der Cache, den ha_live_reader aus demselben Snapshot schreibt, und gelten erst,
wenn der Snapshot für das Feld keinen Wert hat.

Rollen (Erzeugung / Netz / Speicher / Verbraucher) kommen aus dashboard_config;
gleiche Rollen werden intern summiert.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional, Tuple


def _em_dir(base_dir: str) -> str:
    return os.path.join(base_dir, "energy_monitor")


def _read_em_text(base_dir: str, filename: str) -> Optional[str]:
    """RAM zuerst (falls aktiv), sonst SD-Datei."""
    try:
        from ram_cache import is_enabled, read_text

        if is_enabled():
            raw = (read_text(base_dir, filename, default="", scope="energy_monitor") or "").strip()
            return raw if raw else None
    except Exception:
        pass
    path = os.path.join(_em_dir(base_dir), filename)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            v = fh.read().strip()
        return v if v else None
    except Exception:
        return None


def _read_first(base_dir: str, names: list) -> Optional[str]:
    for name in names:
        v = _read_em_text(base_dir, name)
        if v is not None:
            return v
    return None


def _read_json_field(base_dir: str, field: str) -> Optional[str]:
    data = None
    try:
        from ram_cache import is_enabled, read_json

        if is_enabled():
            data = read_json(
                base_dir, "enline_values.json", default=None, scope="energy_monitor"
            )
    except Exception:
        data = None
    if data is None:
        path = os.path.join(_em_dir(base_dir), "enline_values.json")
        try:
            import json

            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    values = data.get("values_kw") or data
    if not isinstance(values, dict):
        return None
    v = values.get(field)
    if v is not None and v != "":
        return str(v)
    return None


def _to_float(s: Optional[str]) -> Optional[float]:
    if s is None:
        return None
    try:
        return float(str(s).replace(",", "."))
    except ValueError:
        return None


def _format_kw(value: float) -> str:
    rounded = round(value, 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return str(rounded)


def _format_soc(value: float) -> str:
    rounded = round(float(value), 1)
    if rounded == int(rounded):
        return str(int(rounded))
    return str(rounded)


VERBRAUCH_GESAMT_FILE = "verbrauch_gesamt_value.txt"
BETRIEB_ANZEIGE_FILE = "betrieb_anzeige_value.txt"


def _write_kw_file(base_dir: str, filename: str, kw: Optional[float]) -> None:
    if kw is None:
        return
    content = _format_kw(kw)
    try:
        from ram_cache import is_enabled, write_text

        if is_enabled():
            write_text(base_dir, filename, content, scope="energy_monitor")
            return
    except Exception:
        pass
    path = os.path.join(_em_dir(base_dir), filename)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception:
        pass


def _total_verbrauch_kw(haus_kw: Optional[float]) -> Optional[float]:
    """Gesamtverbrauch aus Haus-/Verbraucher-Summe (Legacy-Hilfsfunktion)."""
    if haus_kw is None:
        return None
    return float(haus_kw)


def _load_dash_cfg() -> Dict[str, Any]:
    try:
        from dashboard_config import load_config

        return load_config()
    except Exception:
        return {}


def _hidden_builtins(dash_cfg: Dict[str, Any]) -> set:
    try:
        from dashboard_config import hidden_builtins

        return hidden_builtins(dash_cfg)
    except Exception:
        return set(dash_cfg.get("flow_hidden_builtins") or [])


def _signed_ha_field_kw(
    field_key: str,
    ha_cfg: Optional[Dict[str, Any]],
    snapshot: Optional[Dict[str, Any]],
) -> Optional[float]:
    """Live-Feldwert inkl. Sensor-Vorzeichen (+/−) aus dem Mapping-Modal."""
    if not ha_cfg or not snapshot:
        return None
    try:
        from ha_entity_mapping import (
            FIELD_DEFINITIONS,
            compute_field_value,
            normalize_field_entry,
        )

        entry = normalize_field_entry((ha_cfg.get("fields") or {}).get(field_key) or {})
        if not entry.get("enabled") or not entry.get("sensors"):
            return None
        meta = FIELD_DEFINITIONS.get(field_key) or {"value_type": "power_kw"}
        # compute_field_value: jeder Sensor mit sign "+" addiert, "-" subtrahiert
        return compute_field_value(entry, meta, snapshot)
    except Exception:
        return None


def _load_ha_context() -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Mapping und Live-Snapshot. Beides fehlt gemeinsam, dann gilt nur der HA-Cache."""
    try:
        from dashboard_sources import _load_ha_snapshot
        from ha_entity_mapping import load_config as load_ha_config

        return load_ha_config(), _load_ha_snapshot()
    except Exception:
        return None, None


def _collect_role_contributions(
    base_dir: str,
    *,
    pv_f: Optional[float],
    hydro_f: Optional[float],
    grid_f: Optional[float],
    haus_f: Optional[float],
    betrieb_f: Optional[float],
    battery_power_kw: Optional[float],
    dash_cfg: Dict[str, Any],
    ha_cfg: Optional[Dict[str, Any]] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, float], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Summiert sichtbare Punkte nach Rolle (mit Sensor-Vorzeichen +/−).

    Rollensumme = Summe der vorzeichenbehafteten Punktwerte.
    Punktwert = Summe der zugeordneten HA-Sensoren mit Plus-/Minus-Präfix.
    Negative Beiträge (Minus-Präfix) werden abgezogen, nie als Betrag addiert.
    Dateiwerte sind nur der Cache von ha_live_reader, nie eine zweite Quelle.
    """
    from flow_roles import (
        add_to_role_sum,
        builtin_role,
        custom_field_role,
        empty_role_sums,
    )

    hidden = _hidden_builtins(dash_cfg)
    sums = empty_role_sums()
    details: List[Dict[str, Any]] = []

    # Jeder Builtin-Punkt: Live-HA, und nur wenn das fehlt der Datei-Cache.
    builtin_file_fallback = {
        "pv": pv_f,
        "wasserkraft": hydro_f,
        "kelag": grid_f,
        "wohnhaus": haus_f,
        "betrieb": betrieb_f,
        "battery": battery_power_kw,
    }
    builtin_ha_field = {
        "pv": "pv",
        "wasserkraft": "wasserkraft",
        "kelag": "kelag",
        "wohnhaus": "wohnhaus",
        "betrieb": "betrieb",
        "battery": "battery_power",
    }
    for point_key, fallback in builtin_file_fallback.items():
        if point_key in hidden:
            continue
        role = builtin_role(dash_cfg, point_key)
        value = None
        ha_key = builtin_ha_field.get(point_key)
        if ha_key:
            value = _signed_ha_field_kw(ha_key, ha_cfg, snapshot)
        if value is None:
            value = fallback
        # signed value unverändert zur Rollensumme (Minus-Sensor → negativer Beitrag)
        add_to_role_sum(sums, role, value)
        if value is not None:
            details.append({"point": point_key, "role": role, "kw": float(value)})

    custom_fields: Dict[str, Dict[str, Any]] = {}
    try:
        from dashboard_sources import resolve_custom_flow_values

        # resolve_custom_flow_values → compute_field_value (Sensor-Vorzeichen +/−)
        custom_fields = resolve_custom_flow_values(dash_cfg, snapshot)
    except Exception:
        custom_fields = {}

    for field in dash_cfg.get("custom_flow_fields") or []:
        if not field.get("enabled", True):
            continue
        fid = field.get("id")
        if not fid:
            continue
        role = custom_field_role(field)
        entry = custom_fields.get(fid) or {}
        val = entry.get("value_kw")
        add_to_role_sum(sums, role, val)
        if isinstance(entry, dict):
            entry = dict(entry)
            entry["role"] = role
            custom_fields[fid] = entry
        if val is not None:
            details.append({"point": f"custom:{fid}", "role": role, "kw": float(val)})

    return sums, custom_fields, details


def compute_aktueller_verbrauch_kw(
    base_dir: str,
    battery_power_kw: Optional[float] = None,
) -> Optional[str]:
    numbers = direct_role_numbers()
    if numbers and numbers.get("house_kw") is not None:
        return _format_direct_kw(numbers["house_kw"])
    flow = build_flow_response(
        base_dir, battery_soc_loader=None, battery_power_kw=battery_power_kw
    )
    v = flow.get("verbrauch_gesamt")
    return v if v and v != "n/a" else None


def build_flow_response(
    base_dir: str,
    battery_soc_loader: Optional[Callable[[], Optional[str]]] = None,
    battery_power_kw: Optional[float] = None,
) -> Dict[str, Any]:
    grid = _read_first(base_dir, ["energy_value.txt"]) or "n/a"

    hydro = _read_first(
        base_dir,
        ["wasserkraft_value.txt", "wasserkraftwerk_value.txt", "hydro_value.txt"],
    )
    pv = _read_first(base_dir, ["pv_value.txt", "pv_kw.txt", "solar_kw.txt"])
    gesamt = _read_first(base_dir, ["erzeugung_gesamt_value.txt"])
    haus = _read_first(base_dir, ["wohnhaus_value.txt", "haus_value.txt"])
    betrieb = _read_first(
        base_dir, ["betrieb_value.txt", "betrieb_anzeige_value.txt", "betrieb_verbrauch_value.txt"]
    )

    if hydro is None:
        hydro = _read_json_field(base_dir, "wasserkraft")
    if gesamt is None:
        gesamt = _read_json_field(base_dir, "erzeugung_gesamt")
    if pv is None:
        pv = _read_json_field(base_dir, "pv")
    if haus is None:
        haus = _read_json_field(base_dir, "wohnhaus")
    if betrieb is None:
        betrieb = _read_json_field(base_dir, "betrieb")

    pv_f = _to_float(pv if pv not in (None, "n/a") else None)
    hydro_f = _to_float(hydro if hydro not in (None, "n/a") else None)
    grid_f = _to_float(grid if grid not in (None, "n/a") else None)
    haus_f = _to_float(haus if haus not in (None, "n/a") else None)
    betrieb_f = _to_float(betrieb if betrieb not in (None, "n/a") else None)

    dash_cfg = _load_dash_cfg()
    ha_cfg, snapshot = _load_ha_context()
    live_pv = _signed_ha_field_kw("pv", ha_cfg, snapshot)
    if live_pv is not None:
        pv = _format_kw(live_pv)
    live_grid = _signed_ha_field_kw("kelag", ha_cfg, snapshot)
    if live_grid is not None:
        grid = _format_kw(live_grid)
    live_haus = _signed_ha_field_kw("wohnhaus", ha_cfg, snapshot)
    if live_haus is not None:
        haus = _format_kw(live_haus)
    live_hydro = _signed_ha_field_kw("wasserkraft", ha_cfg, snapshot)
    if live_hydro is not None:
        hydro = _format_kw(live_hydro)
    live_betrieb = _signed_ha_field_kw("betrieb", ha_cfg, snapshot)
    role_sums, custom_fields, role_details = _collect_role_contributions(
        base_dir,
        pv_f=pv_f,
        hydro_f=hydro_f,
        grid_f=grid_f,
        haus_f=haus_f,
        betrieb_f=betrieb_f,
        battery_power_kw=battery_power_kw,
        dash_cfg=dash_cfg,
        ha_cfg=ha_cfg,
        snapshot=snapshot,
    )

    # Verbraucher-Summe ersetzt den früheren reinen Wohnhaus-Wert
    verbrauch_f = role_sums.get("verbraucher")
    has_verbraucher = any(d.get("role") == "verbraucher" for d in role_details)
    if not has_verbraucher:
        verbrauch_f = haus_f

    if verbrauch_f is None:
        verbrauch_gesamt = "n/a"
    else:
        verbrauch_gesamt = _format_kw(float(verbrauch_f))

    erzeugung_f = role_sums.get("erzeugung")
    has_erzeugung = any(d.get("role") == "erzeugung" for d in role_details)
    if has_erzeugung:
        erzeugung_gesamt = _format_kw(float(erzeugung_f or 0.0))
    else:
        erzeugung_gesamt = gesamt or "n/a"

    if live_betrieb is not None:
        betrieb_anzeige = _format_kw(live_betrieb)
    elif betrieb_f is None:
        betrieb_anzeige = "n/a"
    else:
        betrieb_anzeige = (
            str(betrieb).strip() if betrieb not in (None, "", "n/a") else _format_kw(betrieb_f)
        )

    if verbrauch_gesamt != "n/a":
        try:
            from ram_cache import is_enabled, write_text

            if is_enabled():
                write_text(
                    base_dir, VERBRAUCH_GESAMT_FILE, verbrauch_gesamt, scope="energy_monitor"
                )
            else:
                raise OSError
        except Exception:
            path = os.path.join(_em_dir(base_dir), VERBRAUCH_GESAMT_FILE)
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(verbrauch_gesamt)
            except Exception:
                pass

    soc_live = _signed_ha_field_kw("battery_soc", ha_cfg, snapshot)
    if soc_live is not None:
        soc = _format_soc(soc_live)
    else:
        soc = battery_soc_loader() if battery_soc_loader else None

    try:
        from flow_roles import normalize_flow_point_roles

        flow_point_roles = normalize_flow_point_roles(dash_cfg.get("flow_point_roles"))
    except Exception:
        flow_point_roles = {}

    consumer_statistics: Dict[str, Any] = {
        "total": {"label": "Verbrauch gesamt", "source": "flow.verbrauch_gesamt", "kw": 0.0},
        "items": [],
    }
    try:
        from dashboard_config import build_consumer_statistics

        consumer_statistics = build_consumer_statistics(
            dash_cfg,
            {
                "role_sums": role_sums,
                "role_details": role_details,
                "custom_fields": custom_fields,
                "haus": haus,
            },
        )
    except Exception:
        pass

    return {
        "grid": grid,
        "hydro": hydro or "n/a",
        "pv": pv or "n/a",
        "haus": haus or "n/a",
        "verbrauch_gesamt": verbrauch_gesamt,
        "betrieb_anzeige": betrieb_anzeige,
        "erzeugung_gesamt": erzeugung_gesamt,
        "battery_soc": soc,
        "custom_fields": custom_fields,
        "role_sums": role_sums,
        "role_details": role_details,
        "flow_point_roles": flow_point_roles,
        "consumer_statistics": consumer_statistics,
    }


_DIRECT_FLOW_SENSOR_NAMES = (
    "PV1 Power",
    "PV2 Power",
    "Battery SOC",
    "Battery Power",
    "Total Grid Power",
    "Total Load Power",
    "Load UPS Power",
    "Load Power",
)


def _format_direct_kw(value: Optional[float]) -> str:
    """kW für die vier Stromfluss-Kacheln, in derselben Genauigkeit wie die Direktlesung."""
    if value is None:
        return "n/a"
    rounded = round(float(value), 3)
    if rounded == 0:
        return "0"
    text = f"{rounded:.3f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _direct_sensor_number(row: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(row, dict) or row.get("value") in (None, ""):
        return None
    try:
        return float(row["value"])
    except (TypeError, ValueError):
        return None


def _mapped_wohnhaus_direct_sensors() -> List[Dict[str, str]]:
    """Gespeicherte Wohnhaus-Sensoren als Solarman-Direktnamen (+ / − / Oder).

    Liest ha_entity_mapping.json. Ohne aktivierte Zuordnung → leere Liste
    (dann greift der Total-Load-Fallback in direct_flow_tile_binding).
    """
    try:
        from flow_roles import normalize_sensor_sign
        from ha_entity_mapping import (
            _direct_sensor_name_for,
            load_config,
            normalize_field_entry,
        )
    except Exception:
        return []
    try:
        cfg = load_config()
        entry = normalize_field_entry((cfg.get("fields") or {}).get("wohnhaus") or {})
    except Exception:
        return []
    if not entry.get("enabled"):
        return []
    out: List[Dict[str, str]] = []
    seen = set()
    for sensor in entry.get("sensors") or []:
        if not isinstance(sensor, dict):
            continue
        raw_id = str(sensor.get("entity_id") or "").strip()
        if not raw_id:
            continue
        name = _direct_sensor_name_for(raw_id)
        if not name or name in seen:
            continue
        sign = normalize_sensor_sign(sensor.get("sign") or "+")
        seen.add(name)
        out.append({"name": name, "sign": sign})
    return out


def _haus_from_direct_sample(
    by_name: Dict[str, Dict[str, Any]],
    *,
    state_fn,
) -> Tuple[Optional[float], Optional[str], List[str]]:
    """Wohnhaus-kW aus Mapping mit + / − / Oder, sonst Total Load Power.

    Die Dialog-Vorzeichen bleiben erhalten (Summe, Differenz, Oder/Max).
    Ohne Zuordnung kein hardcodiertes UPS+Load — nur Total Load Power.
    """
    mapped = _mapped_wohnhaus_direct_sensors()
    if mapped:
        from flow_roles import sum_signed_sensor_values

        value_by_entity: Dict[str, Optional[float]] = {}
        ordered: List[Dict[str, str]] = []
        haus_sensors: List[str] = []
        saw_na = False
        for item in mapped:
            name = item["name"]
            haus_sensors.append(name)
            ordered.append({"entity_id": name, "sign": item.get("sign") or "+"})
            raw = state_fn(name)
            if raw == "NA":
                saw_na = True
                continue
            if not isinstance(raw, (int, float)):
                continue
            # sum_signed arbeitet in kW wie compute_field_value
            value_by_entity[name] = float(raw) / 1000.0
        total = sum_signed_sensor_values(ordered, value_by_entity)
        if total is not None:
            return float(total), None, haus_sensors
        if saw_na:
            return None, "NA", haus_sensors
        return None, None, haus_sensors

    total_load_w = state_fn("Total Load Power")
    if total_load_w == "NA":
        return None, "NA", ["Total Load Power"]
    if isinstance(total_load_w, (int, float)):
        return float(total_load_w) / 1000.0, None, ["Total Load Power"]
    return None, None, ["Total Load Power"]

def direct_flow_tile_binding(sample: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """PV, Netz, Wohnhaus und Batterie aus der direkten Sensorliste.

    Dieselbe Liste wie GET /api/energie/datenquelle, Feld sensors.
    Batterie- und Netzvorzeichen folgen den Steuerkarten: Batterie ist
    negierte Watt/1000, Netz ist Watt/1000. PV ist PV1+PV2 plus Microinverter Power.
    Wohnhaus folgt der gespeicherten Sensor-Zuordnung (ha_entity_mapping);
    ohne Zuordnung Fallback Total Load Power. Home Assistant wird nicht gelesen.
    """
    if sample is None:
        try:
            from bms_handoff import last_direct

            sample = last_direct()
        except Exception:
            return None
    if not isinstance(sample, dict):
        return None
    sensors = sample.get("sensors")
    if not isinstance(sensors, list) or not sensors:
        return None
    by_name: Dict[str, Dict[str, Any]] = {}
    for row in sensors:
        if isinstance(row, dict) and row.get("name"):
            by_name[str(row["name"])] = row
    if not any(name in by_name for name in _DIRECT_FLOW_SENSOR_NAMES):
        return None

    source = "Solarman direkt"
    for name in _DIRECT_FLOW_SENSOR_NAMES:
        row = by_name.get(name)
        if isinstance(row, dict) and row.get("source"):
            source = str(row["source"])
            break

    def _state(name: str):
        row = by_name.get(name)
        if not isinstance(row, dict):
            return None
        if row.get("value") == "NA":
            return "NA"
        return _direct_sensor_number(row)

    pv1 = _state("PV1 Power")
    pv2 = _state("PV2 Power")
    micro = _state("Microinverter Power")
    # PV Complete ist nur String-PV. Mikrowechselrichter bleibt ein eigener Wert.
    if not isinstance(pv1, (int, float)) or not isinstance(pv2, (int, float)):
        pv_kw = None
        pv_text = "NA"
    else:
        pv_kw = (float(pv1) + float(pv2)) / 1000.0
        pv_text = None
    micro_kw = float(micro) / 1000.0 if isinstance(micro, (int, float)) else None
    generation_kw = None if pv_kw is None else pv_kw + (micro_kw or 0.0)
    grid_w = _direct_sensor_number(by_name.get("Total Grid Power"))
    haus_kw, haus_text, haus_sensors = _haus_from_direct_sample(by_name, state_fn=_state)
    soc = _direct_sensor_number(by_name.get("Battery SOC"))
    battery_w = _direct_sensor_number(by_name.get("Battery Power"))
    grid_kw = None if grid_w is None else grid_w / 1000.0
    # Steuerkarte Batterie: negierte Watt/1000. Die Kachel zeigte bisher
    # denselben HA-Wert (relativ zum Register bereits negiert).
    battery_kw = None if battery_w is None else -battery_w / 1000.0
    if battery_kw is None or abs(battery_kw) < 0.0005:
        battery_mode = "idle"
        battery_display = None if battery_kw is None else 0.0
    elif battery_kw < 0:
        battery_mode = "discharging"
        battery_display = round(battery_kw, 3)
    else:
        battery_mode = "charging"
        battery_display = round(battery_kw, 3)

    return {
        "source": source,
        "pv": pv_text or _format_direct_kw(pv_kw),
        "pv_complete_kw": None if pv_kw is None else round(pv_kw, 3),
        "micro_kw": None if micro_kw is None else round(micro_kw, 3),
        "generation_kw": None if generation_kw is None else round(generation_kw, 3),
        "grid": "NA" if _state("Total Grid Power") == "NA" else _format_direct_kw(grid_kw),
        "haus": haus_text or _format_direct_kw(haus_kw),
        "battery_soc": "NA" if _state("Battery SOC") == "NA" else (None if soc is None else _format_soc(soc)),
        "battery_power_kw": None if battery_kw is None else round(battery_kw, 3),
        "battery_mode": battery_mode,
        "battery_display_kw": battery_display,
        "sensors": {
            "pv": ["PV1 Power", "PV2 Power"],
            "micro": "Microinverter Power",
            "battery_soc": "Battery SOC",
            "battery_power": "Battery Power",
            "grid": "Total Grid Power",
            "haus": haus_sensors or ["Total Load Power"],
        },
    }


def _direct_kw_number(text: Any) -> Optional[float]:
    if text in (None, "", "n/a"):
        return None
    try:
        return float(str(text).replace(",", "."))
    except (TypeError, ValueError):
        return None


def direct_role_numbers(sample: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Dieselben vier Direktwerte wie die Stromfluss-Kacheln, in kW bzw. Prozent.

    Erzeugung ist PV1+PV2 plus Microinverter Power, Netz ist Total Grid Power, Verbraucher
    folgt der Wohnhaus-Zuordnung (sonst Total Load Power), Speicher ist die
    Batterieleistung mit dem Kachelvorzeichen.
    Ein gewählter Name, der wie eine Home-Assistant-Entität gespeichert ist,
    wird hier nicht im HA-Snapshot gesucht.
    """
    bound = direct_flow_tile_binding(sample)
    if not bound:
        return None
    return {
        "source": bound.get("source") or "Solarman direkt",
        "pv_kw": bound.get("pv_complete_kw"),
        "micro_kw": bound.get("micro_kw"),
        "generation_kw": bound.get("generation_kw"),
        "grid_kw": _direct_kw_number(bound.get("grid")),
        "house_kw": _direct_kw_number(bound.get("haus")),
        "battery_kw": bound.get("battery_power_kw"),
        "soc_percent": _direct_kw_number(bound.get("battery_soc")),
    }


def apply_direct_role_alignment(
    flow: Dict[str, Any], sample: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Setzt die vier Rollensummen auf die Kachelwerte der direkten Lesung.

    Fehlende Einzelwerte bleiben aus. Sie werden nicht als 0 eingesetzt.
    """
    numbers = direct_role_numbers(sample)
    if not numbers:
        return flow
    sums = flow.get("role_sums")
    if not isinstance(sums, dict):
        from flow_roles import empty_role_sums

        sums = empty_role_sums()
    else:
        sums = dict(sums)
    role_values = (
        ("erzeugung", numbers.get("generation_kw")),
        ("netz", numbers.get("grid_kw")),
        ("verbraucher", numbers.get("house_kw")),
        ("speicher", numbers.get("battery_kw")),
    )
    for role, value in role_values:
        if value is None:
            continue
        sums[role] = round(float(value), 3)
    flow["role_sums"] = sums

    point_values = {
        "pv": numbers.get("pv_kw"),
        "kelag": numbers.get("grid_kw"),
        "wohnhaus": numbers.get("house_kw"),
        "battery": numbers.get("battery_kw"),
    }
    details = flow.get("role_details") if isinstance(flow.get("role_details"), list) else []
    seen = set()
    updated: List[Dict[str, Any]] = []
    for item in details:
        if not isinstance(item, dict):
            updated.append(item)
            continue
        point = item.get("point")
        if point not in point_values:
            updated.append(item)
            continue
        seen.add(point)
        value = point_values[point]
        if value is None:
            continue
        replaced = dict(item)
        replaced["kw"] = round(float(value), 3)
        updated.append(replaced)
    defaults = {
        "pv": "erzeugung",
        "kelag": "netz",
        "wohnhaus": "verbraucher",
        "battery": "speicher",
    }
    for point, value in point_values.items():
        if point in seen or value is None:
            continue
        updated.append({"point": point, "role": defaults[point], "kw": round(float(value), 3)})
    flow["role_details"] = updated

    if numbers.get("pv_kw") is not None:
        flow["pv"] = _format_direct_kw(numbers["pv_kw"])
        flow["micro_kw"] = numbers.get("micro_kw")
        generation = numbers.get("generation_kw")
        if generation is not None:
            flow["erzeugung_gesamt"] = _format_direct_kw(generation)
    if numbers.get("grid_kw") is not None:
        flow["grid"] = _format_direct_kw(numbers["grid_kw"])
    if numbers.get("house_kw") is not None:
        flow["haus"] = _format_direct_kw(numbers["house_kw"])
    if numbers.get("soc_percent") is not None:
        flow["battery_soc"] = _format_soc(numbers["soc_percent"])
    if numbers.get("battery_kw") is not None:
        flow["battery_power_kw"] = numbers["battery_kw"]
    return flow


def apply_direct_flow_tiles(flow: Dict[str, Any], sample: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Überschreibt nur die vier Kachelwerte. Rollensummen bleiben unberührt."""
    bound = direct_flow_tile_binding(sample)
    if not bound:
        flow["pv"] = "n/a"
        flow["grid"] = "n/a"
        flow["haus"] = "n/a"
        flow["battery_soc"] = None
        flow["battery_mode"] = "idle"
        flow["battery_display_kw"] = None
        flow["battery_power_kw"] = None
        flow["node_source"] = None
        return flow
    flow["pv"] = bound["pv"]
    flow["grid"] = bound["grid"]
    flow["haus"] = bound["haus"]
    flow["battery_soc"] = bound["battery_soc"]
    flow["battery_mode"] = bound["battery_mode"]
    flow["battery_display_kw"] = bound["battery_display_kw"]
    flow["battery_power_kw"] = bound["battery_power_kw"]
    flow["node_source"] = bound["source"]
    return flow
