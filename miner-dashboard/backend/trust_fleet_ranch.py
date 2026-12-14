#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Auf einer Gegenstelle: öffentlichen Flottenschlüssel der Ranch in authorized_keys legen.

Aufruf:
  python3 trust_fleet_ranch.py http://100.86.211.24:8080
  python3 trust_fleet_ranch.py   # nutzt FLEET_RANCH_URL oder http://piminer-ranch:8080
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path


def main() -> int:
    base = (
        (sys.argv[1] if len(sys.argv) > 1 else "")
        or os.environ.get("FLEET_RANCH_URL", "").strip()
        or "http://piminer-ranch:8080"
    ).rstrip("/")
    url = base + "/api/fehlerberichte/fern/pubkey"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print("Ranch-Schlüssel nicht lesbar:", exc, file=sys.stderr)
        return 1
    key = str((data or {}).get("public_key") or "").strip()
    if not key.startswith("ssh-"):
        print("Ungültiger Schlüssel von der Ranch.", file=sys.stderr)
        return 1
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    auth = ssh_dir / "authorized_keys"
    existing = auth.read_text(encoding="utf-8") if auth.is_file() else ""
    if key in existing:
        print("Flottenschlüssel ist schon hinterlegt.")
        return 0
    with auth.open("a", encoding="utf-8") as handle:
        if existing and not existing.endswith("\n"):
            handle.write("\n")
        handle.write(key + "\n")
    os.chmod(auth, 0o600)
    print("Flottenschlüssel eingetragen.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
