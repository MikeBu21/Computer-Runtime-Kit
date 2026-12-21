#!/usr/bin/env python3
"""Auflösung von Datenquellen für Stromfluss, Kreis- und Liniendiagramme."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from energy_stats_24h import _battery_entladung_kw, _battery_ladung_kw, _grid_bezug_kw, _grid_verkauf_kw, _parse_kw, _parse_kw_signed

FIELD_TO_FLOW_KEY: Dict[str, str] = {
    "pv": "pv",
    "wasserkraft": "hydro",
    "kelag": "grid",
    "wohnhaus": "haus",
    "betrieb": "betrieb_anzeige",
}

FIELD_TXT_FILES: Dict[str, list] = {
    "pv": ["pv_value.txt"],
    "wasserkraft": ["wasserkraft_value.txt"],
    "kelag": ["energy_value.txt", "kelag_value.txt"],
    "wohnhaus": ["wohnhaus_value.txt"],
    "betrieb": ["betrieb_value.txt", "betrieb_anzeige_value.txt"],
}


def _read_field_txt(field_key: str) -> Optional[float]:
    from pathlib import Path

    base_dir = str(Path(__file__).resolve().parent)
    signed = field_key == "kelag"
    for name in FIELD_TXT_FILES.get(field_key, []):
        raw = ""
        try:
            from ram_cache import is_enabled, read_text

            if is_enabled():
                raw = (
                    read_text(base_dir, name, default="", scope="energy_monitor") or ""
                ).strip()
        except Exception:
            raw = ""
        if not raw:
            path = Path(base_dir) / "energy_monitor" / name
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8").strip()
            except Exception:
                continue
        if not raw or raw == "n/a":
            continue
        try:
            return _parse_kw_signed(raw) if signed else _parse_kw(raw)
        except Exception:
            continue
    return None


def _custom_field_value(field: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    from ha_entity_mapping import compute_field_value

    meta = {"value_type": "power_kw"}
    return compute_field_value(
        {"enabled": True, "sensors": field.get("sensors") or []},
        meta,
        snapshot or {},
    )


def _load_ha_snapshot() -> Optional[Dict[str, Any]]:
    try:
        from energy_monitor.ha_live_reader import load_snapshot

        return load_snapshot()
    except Exception:
        return None


def _field_live_kw(field_key: str, cfg: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    from ha_entity_mapping import FIELD_DEFINITIONS, compute_field_value, load_config, normalize_field_entry

    ha_cfg = cfg if cfg.get("fields") else load_config()
    entry = normalize_field_entry((ha_cfg.get("fields") or {}).get(field_key) or {})
    if not entry.get("enabled") or not entry.get("sensors"):
        return None
    # Solarman-Direktnamen brauchen keinen Home-Assistant-Snapshot.
    meta = FIELD_DEFINITIONS.get(field_key, {"value_type": "power_kw"})
    return compute_field_value(entry, meta, snapshot or {})


def _field_live_percent(field_key: str, cfg: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    from ha_entity_mapping import FIELD_DEFINITIONS, compute_field_value, load_config, normalize_field_entry

    ha_cfg = cfg if cfg.get("fields") else load_config()
    entry = normalize_field_entry((ha_cfg.get("fields") or {}).get(field_key) or {})
    if not entry.get("enabled") or not entry.get("sensors"):
        return None
    meta = FIELD_DEFINITIONS.get(field_key, {"value_type": "percent"})
    return compute_field_value(entry, meta, snapshot or {})


def direct_sensor_source(sign: str, name: str) -> str:
    """Quellenkennung eines einzelnen Solarman-Direktsensors inkl. Vorzeichen."""
    raw_sign = str(sign or "+").strip()
    if raw_sign not in ("+", "-", "oder"):
        raw_sign = "+"
    return f"direct:{raw_sign}:{name}"


def parse_direct_sensor_source(source: str) -> Optional[Dict[str, str]]:
    text = str(source or "").strip()
    if not text.startswith("direct:"):
        return None
    rest = text[7:]
    sign, sep, name = rest.partition(":")
    if not sep or sign not in ("+", "-", "oder"):
        return {"sign": "+", "name": rest}
    name = name.strip()
    if not name:
        return None
    return {"sign": sign, "name": name}


def _direct_mapped_sensor_kw(source: str) -> Optional[float]:
    """kW eines angetippten Direktsensors. Home Assistant wird nicht gelesen."""
    parsed = parse_direct_sensor_source(source)
    if not parsed:
        return None
    from ha_entity_mapping import _direct_sensor_raw

    raw = _direct_sensor_raw(parsed["name"])
    if raw is None:
        return None
    kw = float(raw) / 1000.0
    if parsed["sign"] == "-":
        return -kw
    return kw


def _field_is_direct_names_only(field_key: str, ha_cfg: Optional[Dict[str, Any]]) -> bool:
    """True, wenn das Feld nur Solarman-Namen hat und keine sensor.*-Entity."""
    from ha_entity_mapping import _looks_like_ha_entity, normalize_field_entry

    entry = normalize_field_entry(((ha_cfg or {}).get("fields") or {}).get(field_key) or {})
    sensors = entry.get("sensors") or []
    if not entry.get("enabled") or not sensors:
        return False
    for sensor in sensors:
        entity_id = str(sensor.get("entity_id") or "").strip()
        if not entity_id or entity_id.casefold() == "beispiel":
            return True
        if _looks_like_ha_entity(entity_id):
            return False
    return True


def _consumer_role_kw(
    flow: Dict[str, Any],
    *,
    ha_cfg: Optional[Dict[str, Any]],
    dash_cfg: Optional[Dict[str, Any]],
    snapshot: Optional[Dict[str, Any]],
    battery_kw: Optional[float],
    battery_soc: Optional[float],
) -> Optional[float]:
    """Summe der angehakten Verbraucher. Die Verbrauch-gesamt-Linie zählt nicht mit."""
    from dashboard_config import consumer_points

    total = 0.0
    seen = False
    for point in consumer_points(dash_cfg or {}):
        source = str(point.get("source") or "")
        if source in ("flow.verbrauch_gesamt", "flow.haus"):
            continue
        val = resolve_source_value(
            source,
            flow=flow,
            ha_cfg=ha_cfg,
            dash_cfg=dash_cfg,
            snapshot=snapshot,
            battery_kw=battery_kw,
            battery_soc=battery_soc,
        )
        if val is None:
            continue
        total += float(val)
        seen = True
    if not seen:
        return None
    return round(total, 3)


def _direct_role_numbers() -> Optional[Dict[str, Any]]:
    """Kachelwerte der direkten Lesung. None, wenn die Sensorliste fehlt."""
    try:
        from miner_flow_data import direct_role_numbers

        return direct_role_numbers()
    except Exception:
        return None


def resolve_source_value(
    source: str,
    *,
    flow: Dict[str, Any],
    ha_cfg: Optional[Dict[str, Any]] = None,
    dash_cfg: Optional[Dict[str, Any]] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    battery_kw: Optional[float] = None,
    battery_soc: Optional[float] = None,
) -> Optional[float]:
    """Liefert numerischen Wert für kW oder % je nach Quelle."""
    from dashboard_config import load_config as load_dash_config
    from ha_entity_mapping import load_config as load_ha_config

    ha_cfg = ha_cfg or load_ha_config()
    dash_cfg = dash_cfg or load_dash_config()
    src = str(source or "").strip()
    if src.startswith("direct:"):
        return _direct_mapped_sensor_kw(src)
    # Feld- und eigene Werte kommen aus den Direktnamen. Kein Home-Assistant-Snapshot.
    snapshot = snapshot or {}

    if src.startswith("field."):
        key = src[6:]
        meta = __import__("ha_entity_mapping", fromlist=["FIELD_DEFINITIONS"]).FIELD_DEFINITIONS.get(key, {})
        from flow_roles import point_key_for_field

        aligned = _aligned_flow_point_kw(flow, point_key_for_field(key) or key)
        if aligned is not None and meta.get("value_type") != "percent":
            return aligned
        if meta.get("value_type") == "percent":
            numbers = _direct_role_numbers()
            if numbers and numbers.get("soc_percent") is not None:
                return float(numbers["soc_percent"])
            return _field_live_percent(key, ha_cfg, snapshot)
        return None

    if src.startswith("custom."):
        return _aligned_flow_point_kw(flow, "custom:" + src[7:])

    if src.startswith("flow."):
        key = src[5:]
        numbers = _direct_role_numbers()
        role_sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else {}
        if key == "battery_soc":
            if numbers and numbers.get("soc_percent") is not None:
                return float(numbers["soc_percent"])
            return None
        if key == "battery_power":
            return _role_sum_kw(flow, "speicher")
        if key == "pv":
            return _role_sum_kw(flow, "erzeugung")
        if key in ("grid", "kelag"):
            return _role_sum_kw(flow, "netz")
        if key in ("haus", "wohnhaus", "verbrauch_gesamt"):
            return _role_sum_kw(flow, "verbraucher")
        if numbers:
            if key == "verbrauch_gesamt":
                summed = _consumer_role_kw(
                    flow,
                    ha_cfg=ha_cfg,
                    dash_cfg=dash_cfg,
                    snapshot=snapshot,
                    battery_kw=battery_kw,
                    battery_soc=battery_soc,
                )
                if summed is not None:
                    return summed
        if key == "battery_soc":
            if battery_soc is not None:
                return float(battery_soc)
            raw = flow.get("battery_soc")
            if raw in (None, "", "n/a"):
                return None
            try:
                return float(str(raw).replace("%", "").replace(",", ".").strip())
            except ValueError:
                return None
        if key == "battery_power":
            if battery_kw is not None:
                return float(battery_kw)
            return flow.get("battery_power_kw")
        raw = flow.get(key)
        if raw is None and key == "grid":
            raw = flow.get("kelag")
        if key in ("grid", "kelag"):
            return _parse_kw_signed(raw)
        return _parse_kw(raw)

    if src == "computed.erzeugung":
        role_sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else None
        if role_sums and role_sums.get("erzeugung") is not None:
            try:
                return round(float(role_sums["erzeugung"]), 3)
            except (TypeError, ValueError):
                return None
        return None

    if src == "computed.grid_bezug":
        role_grid = _role_sum_kw(flow, "netz")
        if role_grid is None:
            return None
        return _grid_bezug_kw(role_grid)

    if src == "computed.grid_verkauf":
        role_grid = _role_sum_kw(flow, "netz")
        if role_grid is None:
            return None
        return _grid_verkauf_kw(role_grid)

    if src == "computed.battery_ladung":
        role_battery = _role_sum_kw(flow, "speicher")
        if role_battery is None:
            return None
        return _battery_ladung_kw(role_battery)

    if src == "computed.battery_entladung":
        role_battery = _role_sum_kw(flow, "speicher")
        if role_battery is None:
            return None
        return _battery_entladung_kw(role_battery)

    return None


def _aligned_flow_point_kw(flow: Dict[str, Any], point: str) -> Optional[float]:
    """kW eines Stromfluss-Punkts aus derselben Rollenliste wie die Übersicht."""
    details = flow.get("role_details") if isinstance(flow.get("role_details"), list) else []
    for item in details:
        if isinstance(item, dict) and item.get("point") == point and item.get("kw") is not None:
            try:
                return float(item["kw"])
            except (TypeError, ValueError):
                return None
    return None


def _role_sum_kw(flow: Dict[str, Any], role: str) -> Optional[float]:
    sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else None
    if not sums or sums.get(role) is None:
        return None
    try:
        return float(sums[role])
    except (TypeError, ValueError):
        return None


def resolve_custom_flow_values(
    dash_cfg: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    from miner_flow_data import _format_direct_kw, _hold_flow_channel
    from solarman_sensors import finite_number

    out: Dict[str, Dict[str, Any]] = {}
    for field in dash_cfg.get("custom_flow_fields") or []:
        if not field.get("enabled"):
            continue
        val = finite_number(_custom_field_value(field, snapshot))
        held = _hold_flow_channel("custom:" + str(field.get("id") or ""), val)
        display = _format_direct_kw(held)
        out[field["id"]] = {
            "id": field["id"],
            "name": field.get("name"),
            "icon": field.get("icon", "⚡"),
            "value_kw": held,
            "display": display,
        }
    return out


def integration_kw_for_pie(source: str, flow: Dict[str, Any], battery_kw: Optional[float]) -> Optional[float]:
    """kW-Wert für kWh-Akkumulation."""
    if source in ("flow.battery_soc", "field.battery_soc"):
        return 0.0
    val = resolve_source_value(
        source,
        flow=flow,
        battery_kw=battery_kw,
        battery_soc=flow.get("battery_soc") if isinstance(flow.get("battery_soc"), (int, float)) else None,
    )
    if val is None:
        return None
    # Netz/Kelag: Bezug und Einspeisung getrennt über computed.* — Feldwert kann negativ sein
    if source == "field.kelag":
        return abs(float(val))
    return max(0.0, float(val))


def build_pie_response(
    chart_kwh: Dict[str, float],
    slices: List[Dict[str, Any]],
) -> Dict[str, Any]:
    labels: List[str] = []
    values: List[float] = []
    colors: List[str] = []
    items: List[Dict[str, Any]] = []
    for sl in slices:
        if not sl.get("enabled"):
            continue
        # Die Summe steht separat. Die Torte zeigt die einzelnen Verbraucher.
        if sl.get("managed") == "verbrauch_gesamt" or sl.get("source") == "flow.verbrauch_gesamt":
            continue
        sid = sl["id"]
        val = round(float(chart_kwh.get(sid, 0.0)), 2)
        labels.append(sl.get("label") or sid)
        values.append(val)
        colors.append(sl.get("color") or "#888888")
        items.append({"id": sid, "label": sl.get("label"), "value": val, "color": sl.get("color")})
    total = round(sum(values), 2)
    return {"labels": labels, "values": values, "colors": colors, "items": items, "total": total}
