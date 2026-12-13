# -*- coding: utf-8 -*-
"""Periodischer Neustart der Steuerungsdienste.

Das Intervall bleibt der gesprochene Satz. Es wird nicht auf einen Monat
oder auf drei Monate festgelegt, und deshalb auch kein Timer gestellt.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

BACKEND_DIR = Path(__file__).resolve().parent
SCHEDULE_FILE = BACKEND_DIR / "control_service_restart_schedule.json"

# Bewusst nicht aufgelöst: weder „jeden Monat“ noch „alle drei Monate“.
INTERVAL_UNRESOLVED = "alle drei, oder jedes Monat"


def load_schedule(path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    target = path or SCHEDULE_FILE
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def record_periodic_restart(path: Optional[Path] = None) -> Dict[str, Any]:
    """Merkt den periodischen Neustart, ohne das Intervall festzulegen."""
    target = path or SCHEDULE_FILE
    payload = {
        "enabled": True,
        "interval": INTERVAL_UNRESOLVED,
        "interval_resolved": False,
        "armed": False,
        "note": (
            "Intervall nicht festgelegt. Kein Termin und kein Timer, "
            "bis zwischen alle drei und jedes Monat unterschieden wird."
        ),
        "recorded_at": datetime.now().isoformat(timespec="seconds"),
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload
