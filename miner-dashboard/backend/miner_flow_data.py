#!/usr/bin/env python3
"""
Stromfluss-Daten für Dashboard.

Anzeige-Werte kommen aus den zugeordneten Direktnamen der Datenquellen
(ha_entity_mapping, Solarman-Lesung). Home Assistant wird nicht gelesen.
Dateien unter energy_monitor/ sind nur der letzte geschriebene Cache und gelten,
wenn die direkte Lesung für das Feld keinen Wert hat.

Rollen (Erzeugung / Netz / Speicher / Verbraucher) kommen aus dashboard_config;
gleiche Rollen werden intern summiert.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

_FLOW_HOLD_SEC = 60.0
_FLOW_HOLD: Dict[str, Tuple[float, float]] = {}


def clear_flow_hold() -> None:
    _FLOW_HOLD.clear()


def _hold_flow_channel(name: str, value: Optional[float], now: Optional[float] = None) -> Optional[float]:
    """Letzten endlichen Kanalwert bis 60 s halten."""
    from solarman_sensors import finite_number

    clock = time.time() if now is None else float(now)
    number = finite_number(value)
    if number is not None:
        _FLOW_HOLD[name] = (clock, number)
        return number
    saved = _FLOW_HOLD.get(name)
    if saved is not None and clock - saved[0] <= _FLOW_HOLD_SEC:
        return saved[1]
    return None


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


def _direct_field_number(field_key: str) -> Optional[float]:
    """Feldwert aus den gespeicherten Direktnamen. Home Assistant wird nicht gelesen."""
    try:
        from ha_entity_mapping import (
            FIELD_DEFINITIONS,
            compute_field_value,
            load_config,
            normalize_field_entry,
        )

        cfg = load_config()
        entry = normalize_field_entry((cfg.get("fields") or {}).get(field_key) or {})
        if not entry.get("enabled") or not entry.get("sensors"):
            return None
        meta = FIELD_DEFINITIONS.get(field_key) or {"value_type": "power_kw"}
        return compute_field_value(entry, meta, {})
    except Exception:
        return None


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
) -> Tuple[Dict[str, float], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Summiert sichtbare Punkte nach Rolle (mit Sensor-Vorzeichen +/−).

    Punktwert = direkte Sensornamen aus der Datenquellen-Zuordnung.
    Dateiwerte gelten nur, wenn die direkte Lesung für den Punkt fehlt.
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
        field_key = builtin_ha_field.get(point_key)
        if field_key:
            value = _direct_field_number(field_key)
        if value is None:
            value = fallback
        # signed value unverändert zur Rollensumme (Minus-Sensor → negativer Beitrag)
        add_to_role_sum(sums, role, value)
        if value is not None:
            details.append({"point": point_key, "role": role, "kw": float(value)})

    custom_fields: Dict[str, Dict[str, Any]] = {}
    try:
        from dashboard_sources import resolve_custom_flow_values

        custom_fields = resolve_custom_flow_values(dash_cfg, {})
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


def flow_roles_status() -> Dict[str, Any]:
    """Startprüfung: ohne flow_roles gibt es keine Ersatzwerte."""
    try:
        import flow_roles

        roles = tuple(getattr(flow_roles, "FLOW_ROLES", ()) or ())
        if roles != ("erzeugung", "netz", "speicher", "verbraucher"):
            return {
                "ok": False,
                "library_ok": False,
                "error": "flow_roles.py liefert nicht die vier Rollen.",
            }
        return {"ok": True, "library_ok": True, "roles": list(roles), "error": ""}
    except Exception as exc:
        return {
            "ok": False,
            "library_ok": False,
            "error": f"Rollenbibliothek flow_roles fehlt oder ist unlesbar: {exc}",
        }


def load_role_snapshot(
    base_dir: str,
    battery_soc_loader: Optional[Callable[[], Optional[str]]] = None,
    battery_power_kw: Optional[float] = None,
) -> Dict[str, Any]:
    """Eine Live-Quelle: nur role_sums plus SOC. Keine Kachel-Fallbacks."""
    status = flow_roles_status()
    empty = {
        "ok": False,
        "library_ok": bool(status.get("library_ok")),
        "error": status.get("error") or "Rollenübersicht nicht verfügbar.",
        "erzeugung_kw": None,
        "netz_kw": None,
        "speicher_kw": None,
        "verbraucher_kw": None,
        "soc_percent": None,
        "role_sums": {},
        "flow": {},
    }
    if not status.get("ok"):
        return empty
    try:
        flow = build_flow_response(
            base_dir,
            battery_soc_loader=battery_soc_loader,
            battery_power_kw=battery_power_kw,
        )
        apply_direct_role_alignment(flow)
    except Exception as exc:
        empty["error"] = f"Rollenübersicht nicht lesbar: {exc}"
        return empty
    soc = None
    raw_soc = flow.get("battery_soc")
    if raw_soc not in (None, "", "n/a", "NA"):
        try:
            soc = float(str(raw_soc).replace("%", "").replace(",", ".").strip())
        except (TypeError, ValueError):
            soc = None
    if soc is None:
        try:
            numbers = direct_role_numbers()
            if numbers and numbers.get("soc_percent") is not None:
                soc = float(numbers["soc_percent"])
        except Exception:
            soc = None
    sums = {
        "erzeugung": role_sum_if_present(flow, "erzeugung"),
        "netz": role_sum_if_present(flow, "netz"),
        "speicher": role_sum_if_present(flow, "speicher"),
        "verbraucher": role_sum_if_present(flow, "verbraucher"),
    }
    return {
        "ok": True,
        "library_ok": True,
        "error": "",
        "erzeugung_kw": sums["erzeugung"],
        "netz_kw": sums["netz"],
        "speicher_kw": sums["speicher"],
        "verbraucher_kw": sums["verbraucher"],
        "soc_percent": soc,
        "role_sums": sums,
        "flow": flow,
    }


def compute_aktueller_verbrauch_kw(
    base_dir: str,
    battery_power_kw: Optional[float] = None,
) -> Optional[str]:
    snap = load_role_snapshot(base_dir, battery_power_kw=battery_power_kw)
    value = snap.get("verbraucher_kw")
    if value is None:
        return None
    return _format_direct_kw(value)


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
    live_pv = _direct_field_number("pv")
    if live_pv is not None:
        pv = _format_kw(live_pv)
    live_grid = _direct_field_number("kelag")
    if live_grid is not None:
        grid = _format_kw(live_grid)
    live_haus = _direct_field_number("wohnhaus")
    if live_haus is not None:
        haus = _format_kw(live_haus)
    live_hydro = _direct_field_number("wasserkraft")
    if live_hydro is not None:
        hydro = _format_kw(live_hydro)
    live_betrieb = _direct_field_number("betrieb")
    role_sums, custom_fields, role_details = _collect_role_contributions(
        base_dir,
        pv_f=pv_f,
        hydro_f=hydro_f,
        grid_f=grid_f,
        haus_f=haus_f,
        betrieb_f=betrieb_f,
        battery_power_kw=battery_power_kw,
        dash_cfg=dash_cfg,
    )

    # Verbraucher-Summe ist die Rollenübersicht, kein einzelner Wohnhaus-Sensor.
    verbrauch_f = role_sums.get("verbraucher")
    has_verbraucher = any(d.get("role") == "verbraucher" for d in role_details)
    if not has_verbraucher:
        verbrauch_f = None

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

    soc_live = _direct_field_number("battery_soc")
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
    from solarman_sensors import finite_number

    number = finite_number(value)
    if number is None:
        return "n/a"
    rounded = round(number, 3)
    if rounded == 0:
        return "0"
    text = f"{rounded:.3f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _direct_sensor_number(row: Optional[Dict[str, Any]]) -> Optional[float]:
    from solarman_sensors import finite_number

    if not isinstance(row, dict):
        return None
    return finite_number(row.get("value"))


def _mapped_field_direct_sensors(field_key: str) -> List[Dict[str, str]]:
    """Gespeicherte Sensoren eines Felds. Nur die Namen aus ha_entity_mapping.

    „Beispiel“ ist kein Messwert und wird nicht gesucht. Ohne Zuordnung bleibt
    die Liste leer. Es wird nicht auf einen anderen Sensornamen ausgewichen.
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
        entry = normalize_field_entry((cfg.get("fields") or {}).get(field_key) or {})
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
        if not raw_id or raw_id.casefold() == "beispiel":
            continue
        name = _direct_sensor_name_for(raw_id)
        if not name or name.casefold() == "beispiel" or name in seen:
            continue
        sign = normalize_sensor_sign(sensor.get("sign") or "+")
        seen.add(name)
        out.append({"name": name, "sign": sign})
    return out


def _mapped_wohnhaus_direct_sensors() -> List[Dict[str, str]]:
    """Gespeicherte Wohnhaus-Sensoren als Solarman-Direktnamen (+ / − / Oder)."""
    return _mapped_field_direct_sensors("wohnhaus")


def _ups_kw_from_sample(state_fn) -> Tuple[Optional[float], Optional[str], List[str]]:
    """Load UPS Power in kW. 0 und 0,001 kW bleiben Zahlen."""
    from solarman_sensors import finite_number

    raw = state_fn("Load UPS Power")
    number = finite_number(raw)
    if number is not None:
        held = _hold_flow_channel("sensor:Load UPS Power", number / 1000.0)
        return held, None, ["Load UPS Power"]
    held = _hold_flow_channel("sensor:Load UPS Power", None)
    if held is not None:
        return held, None, ["Load UPS Power"]
    if raw == "NA":
        return None, "n/a", ["Load UPS Power"]
    return None, None, []


def _haus_from_direct_sample(
    by_name: Dict[str, Dict[str, Any]],
    *,
    state_fn,
) -> Tuple[Optional[float], Optional[str], List[str]]:
    """Wohnhaus-kW aus den zugeordneten Namen, mit + / − / Oder.

    Leere oder verworfene Zuordnung fällt auf Load UPS Power zurück.
    Eine vorhandene Wattzahl bleibt eine Zahl, auch 0 und 0,001 kW.
    """
    mapped = _mapped_wohnhaus_direct_sensors()
    if mapped:
        from flow_roles import sum_signed_sensor_values

        from solarman_sensors import finite_number

        value_by_entity: Dict[str, Optional[float]] = {}
        ordered: List[Dict[str, str]] = []
        haus_sensors: List[str] = []
        missing = False
        for item in mapped:
            name = item["name"]
            haus_sensors.append(name)
            ordered.append({"entity_id": name, "sign": item.get("sign") or "+"})
            raw = state_fn(name)
            number = finite_number(raw)
            held = _hold_flow_channel(
                "sensor:" + name,
                None if number is None else number / 1000.0,
            )
            if held is None:
                missing = True
                continue
            # sum_signed arbeitet in kW wie compute_field_value
            value_by_entity[name] = held
        if missing:
            held_total = _hold_flow_channel("haus", None)
            if held_total is not None:
                return held_total, None, haus_sensors
            return None, "n/a", haus_sensors
        total = sum_signed_sensor_values(ordered, value_by_entity)
        if total is not None:
            held_total = _hold_flow_channel("haus", float(total))
            return held_total, None, haus_sensors
        held_total = _hold_flow_channel("haus", None)
        if held_total is not None:
            return held_total, None, haus_sensors
        return None, "n/a", haus_sensors

    return _ups_kw_from_sample(state_fn)

def direct_flow_tile_binding(sample: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """PV, Netz, Wohnhaus und Batterie aus den gespeicherten Sensornamen.

    Die Namen stehen in ha_entity_mapping. Gesucht wird nur in der direkten
    Sensorliste. „Beispiel“ wird nicht gelesen. Home Assistant wird nicht gelesen.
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
    source = "Solarman direkt"
    for row in by_name.values():
        if isinstance(row, dict) and row.get("source"):
            source = str(row["source"])
            break

    def _state(name: str):
        row = by_name.get(name)
        if not isinstance(row, dict):
            return None
        if str(row.get("value") or "").strip().upper() in {"NA", "N/A"}:
            return "NA"
        return _direct_sensor_number(row)

    def _mapped_kw(field_key: str):
        mapped = _mapped_field_direct_sensors(field_key)
        names = [item["name"] for item in mapped]
        if not mapped:
            return None, None, names
        from flow_roles import sum_signed_sensor_values
        from solarman_sensors import finite_number

        ordered: List[Dict[str, str]] = []
        values: Dict[str, Optional[float]] = {}
        missing = False
        for item in mapped:
            raw = _state(item["name"])
            number = finite_number(raw)
            held = _hold_flow_channel(
                "sensor:" + item["name"],
                None if number is None else (number if field_key == "battery_soc" else number / 1000.0),
            )
            ordered.append({"entity_id": item["name"], "sign": item.get("sign") or "+"})
            if held is None:
                missing = True
                continue
            values[item["name"]] = held
        if missing:
            held_total = _hold_flow_channel(field_key, None)
            if held_total is not None:
                return held_total, None, names
            return None, "n/a", names
        total = sum_signed_sensor_values(ordered, values)
        if total is None:
            held_total = _hold_flow_channel(field_key, None)
            if held_total is not None:
                return held_total, None, names
            return None, "n/a", names
        held_total = _hold_flow_channel(field_key, float(total))
        return held_total, None, names

    pv_kw, pv_text, pv_sensors = _mapped_kw("pv")
    grid_kw, grid_text, grid_sensors = _mapped_kw("kelag")
    haus_kw, haus_text, haus_sensors = _haus_from_direct_sample(by_name, state_fn=_state)
    soc_mapped = _mapped_field_direct_sensors("battery_soc")
    soc_names = [item["name"] for item in soc_mapped]
    soc = None
    soc_missing = False
    if not soc_mapped:
        soc_missing = True
    else:
        raw_soc = _state(soc_mapped[0]["name"])
        from solarman_sensors import finite_number

        soc_now = finite_number(raw_soc)
        soc = _hold_flow_channel("battery_soc", soc_now)
        if soc is None:
            soc_missing = True
    battery_kw, battery_text, battery_sensors = _mapped_kw("battery_power")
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
        "pv_complete_kw": None if pv_kw is None else round(float(pv_kw), 3),
        "micro_kw": None,
        "generation_kw": None if pv_kw is None else round(float(pv_kw), 3),
        "grid": grid_text or _format_direct_kw(grid_kw),
        "haus": haus_text or _format_direct_kw(haus_kw),
        "battery_soc": "NA" if soc_missing else _format_soc(soc),
        "battery_power_kw": None if battery_kw is None else round(battery_kw, 3),
        "battery_mode": battery_mode,
        "battery_display_kw": battery_display,
        "sensors": {
            "pv": pv_sensors,
            "battery_soc": soc_names[0] if soc_names else "",
            "battery_power": battery_sensors,
            "grid": grid_sensors[0] if len(grid_sensors) == 1 else grid_sensors,
            "haus": haus_sensors,
        },
    }


def _direct_kw_number(text: Any) -> Optional[float]:
    from solarman_sensors import finite_number

    return finite_number(text)


def direct_role_numbers(sample: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Dieselben vier Direktwerte wie die Stromfluss-Kacheln, in kW bzw. Prozent.

    PV, Netz, Wohnhaus und Batterie sind die gespeicherten Sensornamen.
    Fehlt ein Name in der Liste, bleibt der Wert aus. „Beispiel“ wird nicht gelesen.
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


def role_sum_if_present(flow: Optional[Dict[str, Any]], role: str) -> Optional[float]:
    """Rollensumme nur, wenn mindestens ein Feld dieser Rolle einen Wert hat."""
    if not isinstance(flow, dict):
        return None
    details = flow.get("role_details") if isinstance(flow.get("role_details"), list) else []
    seen = False
    for item in details:
        if not isinstance(item, dict) or item.get("role") != role or item.get("kw") is None:
            continue
        seen = True
        break
    if not seen:
        return None
    sums = flow.get("role_sums") if isinstance(flow.get("role_sums"), dict) else {}
    try:
        return round(float(sums.get(role)), 3)
    except (TypeError, ValueError):
        return None


def apply_direct_role_alignment(
    flow: Dict[str, Any], sample: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Gleicht die vier Kachelwerte an und summiert danach jede Rolle aus allen Feldern.

    Zusätzliche Stromfluss-Felder derselben Rolle bleiben in der Summe.
    Fehlende Einzelwerte bleiben aus. Sie werden nicht als 0 eingesetzt.
    """
    numbers = direct_role_numbers(sample)
    if not numbers:
        return flow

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
    hidden = set()
    try:
        from dashboard_config import hidden_builtins, load_config as load_dash_config

        hidden = hidden_builtins(load_dash_config())
    except Exception:
        hidden = set()
    for point, value in point_values.items():
        if point in seen or value is None or point in hidden:
            continue
        # Nur sichtbare Punkte, mit der konfigurierten Rolle, nicht mit einem Default.
        try:
            from flow_roles import builtin_role

            role = builtin_role(_load_dash_cfg(), point)
        except Exception:
            role = defaults[point]
        updated.append({"point": point, "role": role, "kw": round(float(value), 3)})
    flow["role_details"] = updated

    from flow_roles import add_to_role_sum, empty_role_sums

    sums = empty_role_sums()
    for item in updated:
        if not isinstance(item, dict):
            continue
        add_to_role_sum(sums, item.get("role"), item.get("kw"))
    flow["role_sums"] = sums
    if any(isinstance(item, dict) and item.get("role") == "verbraucher" for item in updated):
        flow["verbrauch_gesamt"] = _format_direct_kw(sums.get("verbraucher"))
    if any(isinstance(item, dict) and item.get("role") == "erzeugung" for item in updated):
        flow["erzeugung_gesamt"] = _format_direct_kw(sums.get("erzeugung"))

    if numbers.get("pv_kw") is not None:
        flow["pv"] = _format_direct_kw(numbers["pv_kw"])
        flow["micro_kw"] = numbers.get("micro_kw")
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
        held_pv = _hold_flow_channel("tile:pv", None)
        held_grid = _hold_flow_channel("tile:grid", None)
        held_haus = _hold_flow_channel("tile:haus", None)
        held_bat = _hold_flow_channel("tile:battery", None)
        held_soc = _hold_flow_channel("tile:soc", None)
        flow["pv"] = _format_direct_kw(held_pv)
        flow["grid"] = _format_direct_kw(held_grid)
        flow["haus"] = _format_direct_kw(held_haus)
        flow["battery_soc"] = None if held_soc is None else held_soc
        flow["battery_power_kw"] = held_bat
        if held_bat is None or abs(held_bat) < 0.0005:
            flow["battery_mode"] = "idle"
            flow["battery_display_kw"] = None if held_bat is None else 0.0
        elif held_bat < 0:
            flow["battery_mode"] = "discharging"
            flow["battery_display_kw"] = round(held_bat, 3)
        else:
            flow["battery_mode"] = "charging"
            flow["battery_display_kw"] = round(held_bat, 3)
        flow["node_source"] = None
        return flow
    pv_kw = _hold_flow_channel("tile:pv", _direct_kw_number(bound.get("pv")))
    grid_kw = _hold_flow_channel("tile:grid", _direct_kw_number(bound.get("grid")))
    haus_kw = _hold_flow_channel("tile:haus", _direct_kw_number(bound.get("haus")))
    bat_kw = _hold_flow_channel("tile:battery", bound.get("battery_power_kw"))
    soc_kw = _hold_flow_channel("tile:soc", _direct_kw_number(bound.get("battery_soc")))
    flow["pv"] = _format_direct_kw(pv_kw)
    flow["grid"] = _format_direct_kw(grid_kw)
    flow["haus"] = _format_direct_kw(haus_kw)
    flow["battery_soc"] = None if soc_kw is None else soc_kw
    flow["battery_power_kw"] = bat_kw
    if bat_kw is None or abs(bat_kw) < 0.0005:
        flow["battery_mode"] = "idle"
        flow["battery_display_kw"] = None if bat_kw is None else 0.0
    elif bat_kw < 0:
        flow["battery_mode"] = "discharging"
        flow["battery_display_kw"] = round(bat_kw, 3)
    else:
        flow["battery_mode"] = "charging"
        flow["battery_display_kw"] = round(bat_kw, 3)
    flow["node_source"] = bound["source"]
    return flow
