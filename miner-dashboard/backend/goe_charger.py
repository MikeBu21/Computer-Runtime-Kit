# -*- coding: utf-8 -*-
"""Go-e Charger: lokaler Speicher, Cloud- und Lokal-API."""
from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent
CHARGERS_FILE = BACKEND_DIR / "goe_chargers.json"
STATUS_FILTER = "sse,fna,fwv,car,amp,ama,nrg,wh,lmo,fup,frc,acu,alw"
REQUEST_TIMEOUT_SEC = 6
SERIAL_RE = re.compile(r"^\d{1,6}$")
HOST_RE = re.compile(
    r"^(?:(?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)$"
)
CAR_LABELS = {
    0: "Fehler",
    1: "Bereit, kein Auto",
    2: "Lädt",
    3: "Wartet auf Auto",
    4: "Fertig",
    5: "Fehler",
}


def normalize_serial(raw: Any) -> str:
    text = str(raw or "").strip()
    if not SERIAL_RE.match(text):
        raise ValueError("Die Seriennummer muss aus 6 Ziffern bestehen.")
    return text.zfill(6)


def validate_api_key(raw: Any) -> str:
    key = str(raw or "").strip()
    if not key:
        raise ValueError("Der Cloud-API-Key fehlt.")
    if any(ch.isspace() for ch in key):
        raise ValueError("Der API-Key darf keine Leerzeichen enthalten.")
    return key


def validate_host(raw: Any) -> str:
    host = str(raw or "").strip()
    if host.startswith("http://"):
        host = host[7:]
    if host.startswith("https://"):
        host = host[8:]
    host = host.split("/")[0].strip()
    if not host:
        raise ValueError("Die lokale IP-Adresse oder der Hostname fehlt.")
    if not HOST_RE.match(host):
        raise ValueError("Die lokale Adresse ist ungültig. Bitte IP oder Hostname eintragen.")
    if re.match(r"^(?:\d{1,3}\.){3}\d{1,3}$", host):
        parts = [int(p) for p in host.split(".")]
        if any(p > 255 for p in parts):
            raise ValueError("Die IP-Adresse ist ungültig.")
    return host


def mask_key(key: str) -> str:
    text = str(key or "")
    if len(text) <= 4:
        return "••••"
    return "••••" + text[-4:]


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def load_chargers() -> List[Dict[str, Any]]:
    data = _read_json(CHARGERS_FILE, [])
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in data:
        if isinstance(item, dict) and item.get("serial"):
            out.append(item)
    return out


def save_chargers(chargers: List[Dict[str, Any]]) -> None:
    CHARGERS_FILE.write_text(
        json.dumps(chargers, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def public_charger(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "serial": item.get("serial"),
        "label": item.get("label") or item.get("fna") or f"Go-e {item.get('serial')}",
        "host": item.get("host") or "",
        "note": item.get("note") or "",
        "firmware": item.get("firmware") or "",
        "api_key_masked": mask_key(str(item.get("api_key") or "")),
        "local_ok": bool(item.get("local_ok")),
        "cloud_ok": bool(item.get("cloud_ok")),
    }


def public_chargers() -> List[Dict[str, Any]]:
    return [public_charger(item) for item in load_chargers()]


def find_charger(serial: str) -> Optional[Dict[str, Any]]:
    wanted = normalize_serial(serial)
    for item in load_chargers():
        try:
            if normalize_serial(item.get("serial")) == wanted:
                return item
        except ValueError:
            continue
    return None


def _http_json(url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            code = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        code = int(exc.code)
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise ConnectionError(str(exc.reason if hasattr(exc, "reason") else exc)) from exc
    data: Any = None
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = raw
    return code, data


def _cloud_headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def cloud_status(serial: str, api_key: str, filt: str = STATUS_FILTER) -> Dict[str, Any]:
    serial_n = normalize_serial(serial)
    key = validate_api_key(api_key)
    query = urllib.parse.urlencode({"filter": filt, "age": 30})
    url = f"https://{serial_n}.api.v3.go-e.io/api/status?{query}"
    code, data = _http_json(url, _cloud_headers(key))
    if code == 403:
        raise ConnectionError("Wallbox offline oder Cloud-API noch aus.")
    if code == 404:
        raise ConnectionError(
            "Schlüssel und Nummer stimmen, aber die Wallbox sendet gerade keine Daten. Kurz warten und erneut testen."
        )
    if code != 200 or not isinstance(data, dict):
        raise ConnectionError("Die Cloud-API hat die Anfrage abgelehnt. Key in der App neu kopieren.")
    return data


def local_status(host: str, filt: str = STATUS_FILTER) -> Dict[str, Any]:
    host_n = validate_host(host)
    query = urllib.parse.urlencode({"filter": filt})
    url = f"http://{host_n}/api/status?{query}"
    code, data = _http_json(url)
    if code != 200 or not isinstance(data, dict):
        raise ConnectionError(
            "Lokal nicht erreichbar. IP prüfen, lokale API einschalten, Pi und Wallbox im selben Netz."
        )
    return data


def _encode_set_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def local_set(host: str, values: Dict[str, Any]) -> Dict[str, Any]:
    host_n = validate_host(host)
    query = urllib.parse.urlencode(
        {key: _encode_set_value(val) for key, val in values.items()},
    )
    url = f"http://{host_n}/api/set?{query}"
    code, data = _http_json(url)
    if code != 200:
        raise ConnectionError("Die lokale API hat das Setzen abgelehnt.")
    return data if isinstance(data, dict) else {"ok": True}


def cloud_set(serial: str, api_key: str, values: Dict[str, Any]) -> Dict[str, Any]:
    serial_n = normalize_serial(serial)
    key = validate_api_key(api_key)
    query = urllib.parse.urlencode(
        {name: _encode_set_value(val) for name, val in values.items()},
    )
    url = f"https://{serial_n}.api.v3.go-e.io/api/set?{query}"
    code, data = _http_json(url, _cloud_headers(key))
    if code not in (200, 202):
        raise ConnectionError("Die Cloud-API hat das Setzen abgelehnt.")
    return data if isinstance(data, dict) else {"ok": True}


def _serial_from_status(data: Dict[str, Any]) -> str:
    raw = data.get("sse")
    if raw is None:
        return ""
    try:
        return normalize_serial(raw)
    except ValueError:
        return str(raw).strip()


def test_connection(serial: str, api_key: str, host: str) -> Dict[str, Any]:
    serial_n = normalize_serial(serial)
    key = validate_api_key(api_key)
    host_n = validate_host(host)
    cloud = cloud_status(serial_n, key)
    cloud_serial = _serial_from_status(cloud)
    if cloud_serial and cloud_serial != serial_n:
        raise ValueError("Die Seriennummer passt nicht zur Wallbox in der Cloud.")
    local_ok = False
    local_error = ""
    local: Dict[str, Any] = {}
    try:
        local = local_status(host_n)
        local_ok = True
        local_serial = _serial_from_status(local)
        if local_serial and local_serial != serial_n:
            local_ok = False
            local_error = "Die lokale Wallbox hat eine andere Seriennummer."
    except Exception as exc:
        local_error = str(exc)
    car = cloud.get("car")
    return {
        "ok": True,
        "serial": serial_n,
        "label": cloud.get("fna") or local.get("fna") or f"Go-e {serial_n}",
        "firmware": cloud.get("fwv") or local.get("fwv") or "",
        "car": car,
        "car_label": CAR_LABELS.get(int(car), "Unbekannt") if isinstance(car, (int, float)) else "Unbekannt",
        "cloud_ok": True,
        "local_ok": local_ok,
        "local_error": local_error,
        "message": (
            "Cloud und lokale API erreichbar."
            if local_ok
            else "Cloud erreichbar. Überschussladen geht erst mit lokaler API."
        ),
    }


def add_charger(
    serial: str,
    api_key: str,
    host: str,
    label: str = "",
    note: str = "",
) -> Dict[str, Any]:
    serial_n = normalize_serial(serial)
    if find_charger(serial_n):
        raise ValueError("Diese Seriennummer ist schon hinzugefügt.")
    tested = test_connection(serial_n, api_key, host)
    chargers = load_chargers()
    item = {
        "serial": serial_n,
        "api_key": validate_api_key(api_key),
        "host": validate_host(host),
        "label": (label or "").strip() or tested["label"],
        "note": (note or "").strip(),
        "firmware": tested.get("firmware") or "",
        "cloud_ok": True,
        "local_ok": bool(tested.get("local_ok")),
        "manufacturer": "go-e",
    }
    chargers.append(item)
    save_chargers(chargers)
    public = public_charger(item)
    public["message"] = tested["message"]
    public["local_error"] = tested.get("local_error") or ""
    return public


def remove_charger(serial: str) -> None:
    serial_n = normalize_serial(serial)
    chargers = [item for item in load_chargers() if str(item.get("serial")) != serial_n]
    save_chargers(chargers)


def charger_live_status(item: Dict[str, Any]) -> Dict[str, Any]:
    host = str(item.get("host") or "")
    data: Dict[str, Any] = {}
    source = ""
    error = ""
    if host:
        try:
            data = local_status(host)
            source = "local"
        except Exception as exc:
            error = str(exc)
    if not data:
        try:
            data = cloud_status(str(item.get("serial")), str(item.get("api_key") or ""))
            source = "cloud"
            error = ""
        except Exception as exc:
            error = error or str(exc)
    car = data.get("car")
    nrg = data.get("nrg") if isinstance(data.get("nrg"), list) else []
    power_w = None
    if len(nrg) > 11:
        try:
            power_w = float(nrg[11])
        except (TypeError, ValueError):
            power_w = None
    plugged = isinstance(car, (int, float)) and int(car) >= 2
    return {
        "ok": bool(data),
        "source": source,
        "error": error,
        "car": car,
        "car_label": CAR_LABELS.get(int(car), "Unbekannt") if isinstance(car, (int, float)) else "Unbekannt",
        "plugged": plugged,
        "amp": data.get("amp"),
        "power_kw": round(power_w / 1000.0, 3) if power_w is not None else None,
        "firmware": data.get("fwv") or item.get("firmware") or "",
        "label": data.get("fna") or item.get("label"),
    }
