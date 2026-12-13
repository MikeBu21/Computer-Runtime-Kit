# -*- coding: utf-8 -*-
"""Fehlerberichte und Änderungswünsche der anderen Steuerungen.

Jede Steuerung schreibt ihren Stand nach backups/berichte.json im öffentlichen
Anlagen-Repo. Die Hauptsteuerung liest ihn und zeigt ihn unter Fehlerberichte,
zusammen mit der Backup-Dokumentation aus dem Katalog. Nebensteuerungen
behalten ihre bisherige Seite.
"""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import anlagenstand

REPORTS_NAME = "berichte.json"


def choose_wishes(pending: str, sent: str) -> str:
    """Offener Wunsch gewinnt, sonst der zuletzt per Telegram verschickte."""
    return (pending or "").strip() or (sent or "").strip()


def show_backup_index(publisher: bool) -> bool:
    """Auf der Hauptsteuerung liegt die Geräteliste unter Fehlerberichte."""
    return not publisher


def _reports_url() -> str:
    return (
        f"{anlagenstand.API_ROOT}/repos/{anlagenstand.OWNER}/{anlagenstand.REPO_NAME}"
        f"/contents/backups/{REPORTS_NAME}"
    )


def _backup_doku(device: Dict[str, Any]) -> Dict[str, Any]:
    backups = [item for item in (device.get("backups") or []) if isinstance(item, dict)]
    backups.sort(key=lambda item: str(item.get("at") or ""), reverse=True)
    key = ""
    for item in backups:
        key = str(item.get("code") or "").strip()
        if key:
            break
    return {
        "serial": str(device.get("serial") or ""),
        "key": key,
        "backups": [
            {
                "file": str(item.get("file") or ""),
                "at": str(item.get("at") or ""),
                "code": str(item.get("code") or ""),
            }
            for item in backups
        ],
    }


def _blank_section(name: str, serial: str = "") -> Dict[str, Any]:
    return {
        "name": name or "Unbekannt",
        "serial": serial,
        "key": "",
        "backups": [],
        "wishes": "",
        "findings": [],
        "severity_counts": {"critical": 0, "error": 0, "warning": 0},
        "period_start": "",
        "total": 0,
        "available": False,
        "updated_at": "",
        "sent": [],
    }


def _is_self(device_id: Any, serial: Any, self_id: str, self_serial: str) -> bool:
    if self_id and str(device_id or "") == self_id:
        return True
    left = str(serial or "").strip().casefold()
    right = str(self_serial or "").strip().casefold()
    return bool(left and right and left == right)


def _apply_report(section: Dict[str, Any], report: Dict[str, Any]) -> None:
    if not section.get("name") or section["name"] == "Unbekannt":
        section["name"] = str(report.get("name") or section["name"] or "Unbekannt")
    if not section.get("serial"):
        section["serial"] = str(report.get("serial") or "")
    section["wishes"] = str(report.get("wishes") or "")
    findings = report.get("findings") if isinstance(report.get("findings"), list) else []
    section["findings"] = [item for item in findings if isinstance(item, dict)]
    counts = report.get("severity_counts") if isinstance(report.get("severity_counts"), dict) else {}
    section["severity_counts"] = {
        "critical": int(counts.get("critical") or 0),
        "error": int(counts.get("error") or 0),
        "warning": int(counts.get("warning") or 0),
    }
    section["period_start"] = str(report.get("period_start") or "")
    section["total"] = int(report.get("total") or 0)
    section["available"] = bool(report.get("available"))
    section["updated_at"] = str(report.get("updated_at") or "")
    sent = report.get("sent") if isinstance(report.get("sent"), list) else []
    section["sent"] = [item for item in sent if isinstance(item, dict)]


def fleet_sections(
    reports: List[Dict[str, Any]],
    devices: List[Dict[str, Any]],
    *,
    self_id: str = "",
    self_serial: str = "",
) -> List[Dict[str, Any]]:
    """Andere Steuerungen, eine nach der anderen, Backup-Doku am jeweiligen Block."""
    sections: Dict[str, Dict[str, Any]] = {}
    serial_index: Dict[str, str] = {}

    for device in devices:
        if not isinstance(device, dict) or device.get("id") == "_unbekannt":
            continue
        if _is_self(device.get("id"), device.get("serial"), self_id, self_serial):
            continue
        doku = _backup_doku(device)
        section = _blank_section(str(device.get("name") or "Unbekannt"), doku["serial"])
        section["key"] = doku["key"]
        section["backups"] = doku["backups"]
        key = str(device.get("id") or "") or "name:" + section["name"].casefold()
        section["id"] = key
        sections[key] = section
        if section["serial"]:
            serial_index[section["serial"].casefold()] = key

    for report in reports:
        if not isinstance(report, dict):
            continue
        if _is_self(report.get("id"), report.get("serial"), self_id, self_serial):
            continue
        key = str(report.get("id") or "")
        if key and key in sections:
            _apply_report(sections[key], report)
            continue
        serial = str(report.get("serial") or "").strip().casefold()
        if serial and serial in serial_index:
            _apply_report(sections[serial_index[serial]], report)
            continue
        section = _blank_section(str(report.get("name") or "Unbekannt"), str(report.get("serial") or ""))
        _apply_report(section, report)
        key = key or "name:" + section["name"].casefold()
        section["id"] = key
        sections[key] = section

    rows = list(sections.values())
    rows.sort(key=lambda item: str(item.get("name") or "").lower())
    return rows


def merge_reports(index: Dict[str, Any], snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Ersetzt den Eintrag derselben Steuerung. Die anderen bleiben stehen."""
    controllers: List[Dict[str, Any]] = []
    own = str(snapshot.get("id") or "")
    for raw in index.get("controllers") or []:
        if isinstance(raw, dict) and str(raw.get("id") or "") != own:
            controllers.append(raw)
    controllers.append(snapshot)
    controllers.sort(key=lambda item: str(item.get("name") or "").lower())
    return {"v": 1, "controllers": controllers}


def read_reports_index() -> Tuple[Dict[str, Any], Optional[str]]:
    code, body = anlagenstand._github_json("GET", _reports_url())
    if code == 404:
        return {"v": 1, "controllers": []}, None
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    if code != 200 or not isinstance(body, dict):
        raise RuntimeError(f"Berichtsstand nicht lesbar ({code}).")
    try:
        data = json.loads(base64.b64decode(str(body.get("content") or "")).decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Berichtsstand ist unlesbar.") from exc
    if not isinstance(data, dict):
        data = {"v": 1, "controllers": []}
    sha = str(body.get("sha") or "").strip() or None
    return data, sha


def write_reports_index(index: Dict[str, Any], sha: Optional[str]) -> int:
    payload: Dict[str, Any] = {
        "message": "Berichtsstand aktualisiert",
        "content": base64.b64encode(
            json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii"),
        "branch": anlagenstand.BRANCH,
    }
    if sha:
        payload["sha"] = sha
    code, _body = anlagenstand._github_json("PUT", _reports_url(), payload)
    return code


def publish_snapshot(snapshot: Dict[str, Any]) -> None:
    code = 0
    for attempt in range(3):
        index, sha = read_reports_index()
        merged = merge_reports(index, snapshot)
        code = write_reports_index(merged, sha)
        if code in (200, 201):
            return
        if code in (409, 422) and attempt < 2:
            time.sleep(1)
            continue
        break
    if code in (401, 403):
        raise RuntimeError("Hinterlegte GitHub-Anmeldung fehlt oder wurde abgelehnt.")
    raise RuntimeError(f"Berichtsstand nicht geschrieben ({code}).")


def _sent_summaries(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    from error_reports_ui import list_packages

    rows = []
    for item in list_packages(Path(str(cfg["sent_dir"])), "sent")[:8]:
        rows.append(
            {
                "label": item.get("label") or "",
                "event_count": int(item.get("event_count") or 0),
                "period_label": item.get("period_label") or "",
                "generated_at": item.get("generated_at") or "",
            }
        )
    return rows


def local_snapshot() -> Dict[str, Any]:
    from error_reports_ui import live_findings, load_pipeline_config, load_wishes

    cfg = load_pipeline_config()
    live = live_findings(cfg)
    sent_text = ""
    try:
        sent_text = (Path(str(cfg["sent_dir"])) / "steuerung-wuensche.txt").read_text(encoding="utf-8")
    except OSError:
        sent_text = ""
    return {
        "id": anlagenstand.controller_identity(),
        "name": anlagenstand.device_name(),
        "serial": anlagenstand.controller_serial(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "wishes": choose_wishes(load_wishes(cfg), sent_text),
        "findings": live.get("top") or [],
        "severity_counts": live.get("severity_counts") or {},
        "period_start": live.get("period_start") or "",
        "total": int(live.get("total") or 0),
        "available": bool(live.get("available")),
        "sent": _sent_summaries(cfg),
    }


def publish_local() -> None:
    publish_snapshot(local_snapshot())


def other_controllers() -> List[Dict[str, Any]]:
    index, _sha = read_reports_index()
    catalog, _catalog_sha = anlagenstand._read_catalog()
    reports = index.get("controllers") if isinstance(index.get("controllers"), list) else []
    devices = catalog.get("devices") if isinstance(catalog.get("devices"), list) else []
    return fleet_sections(
        reports,
        devices,
        self_id=anlagenstand.controller_identity(),
        self_serial=anlagenstand.controller_serial(),
    )
