# -*- coding: utf-8 -*-
"""Probe: wie schnell übernimmt der SG04LP3 die Programmleistung 0x009A–0x009F?

watch SEK          nur lesen: 0x006D, Programmleistung, Batterie, Netz, Hauslast
step SEK W [W ...] je Wert: alle sechs Programmleistungen schreiben, Rücklesen und
                   Batterieleistung bis zur Übernahme verfolgen, SEK halten; danach den
                   Ausgangsstand zurückschreiben. Nur bei pausierter Steuerung
                   (direct_register_writes_enabled false), der Probe-Prozess schreibt selbst.

Jede Probe landet als JSON-Zeile in --out (Standard: /tmp/tou_probe.jsonl).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import bms_handoff  # noqa: E402
from bms_seite import _writer_serial, load_settings, read_solarman_span, write_solarman_multiple  # noqa: E402

PROGRAM_POWER = 0x009A
MAX_DISCHARGE = 0x006D
SETTLE_TOLERANCE_W = 150
SETTLE_TIMEOUT_SEC = 60


def _signed(word: int) -> int:
    return word - 0x10000 if word >= 0x8000 else word


class Link:
    def __init__(self) -> None:
        settings = load_settings()
        self.host = settings["modbus_host"]
        self.port = int(settings["modbus_port"])
        self.unit = int(settings["modbus_unit"])
        self.serial = int(_writer_serial(settings) or 0)
        if not self.serial:
            raise SystemExit("Solarman-Seriennummer fehlt")

    def read(self, address: int, count: int = 1):
        for attempt in range(4):
            try:
                return read_solarman_span(self.host, self.port, self.unit, self.serial, address, count, timeout=3.0)
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(0.3)

    def write(self, address: int, value: int) -> float:
        for attempt in range(4):
            try:
                write_solarman_multiple(self.host, self.port, self.unit, self.serial, address, value)
                return time.time()
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(0.3)
        return time.time()

    def sample(self) -> dict:
        started = time.time()
        program = self.read(PROGRAM_POWER, 6)
        discharge = self.read(MAX_DISCHARGE, 1)[0]
        battery = self.read(0x024C, 3)
        grid = self.read(0x0271, 1)[0]
        load = self.read(0x028D, 1)[0]
        return {
            "t": round(started, 3),
            "read_ms": int((time.time() - started) * 1000),
            "program_w": program,
            "max_discharge_a": discharge,
            "soc": battery[0],
            "battery_w": _signed(battery[2]),
            "grid_w": _signed(grid),
            "load_w": load,
        }


def _emit(out, row: dict) -> None:
    out.write(json.dumps(row) + "\n")
    out.flush()
    print(json.dumps(row), flush=True)


def watch(link: Link, seconds: float, out) -> None:
    end = time.time() + seconds
    while time.time() < end:
        _emit(out, {"kind": "watch", **link.sample()})
        time.sleep(0.5)


def _settled(row: dict, target_w: int) -> bool:
    """Batterie hält die Grenze: entweder knapp an ihr oder darunter, weil das Haus weniger braucht."""
    battery = row["battery_w"]
    demand = row["load_w"]
    expected = min(int(target_w), max(0, demand))
    return abs(battery - expected) <= SETTLE_TOLERANCE_W or (battery <= target_w + SETTLE_TOLERANCE_W and row["grid_w"] <= 150)


def step(link: Link, values, hold: float, out) -> None:
    bms_handoff.testing_allow_register_writes(True)
    original = link.read(PROGRAM_POWER, 6)
    _emit(out, {"kind": "original", "program_w": original, "t": time.time()})
    try:
        for target in values:
            before = link.sample()
            _emit(out, {"kind": "before", "target_w": target, **before})
            t0 = time.time()
            acks = [round(link.write(PROGRAM_POWER + index, int(target)) - t0, 3) for index in range(6)]
            t_written = time.time()
            readback_at = None
            settled_at = None
            rows = []
            while time.time() - t0 < max(hold, SETTLE_TIMEOUT_SEC if settled_at is None else 0):
                row = link.sample()
                row["since_write_s"] = round(row["t"] - t0, 3)
                rows.append(row)
                if readback_at is None and all(int(v) == int(target) for v in row["program_w"]):
                    readback_at = row["since_write_s"]
                if settled_at is None and _settled(row, target):
                    settled_at = row["since_write_s"]
                _emit(out, {"kind": "step", "target_w": target, **row})
                if time.time() - t0 >= hold and settled_at is not None:
                    break
                time.sleep(0.3)
            _emit(
                out,
                {
                    "kind": "result",
                    "target_w": target,
                    "write_acks_s": acks,
                    "write_total_s": round(t_written - t0, 3),
                    "readback_s": readback_at,
                    "settled_s": settled_at,
                    "battery_before_w": before["battery_w"],
                    "battery_after_w": rows[-1]["battery_w"] if rows else None,
                    "grid_before_w": before["grid_w"],
                    "grid_after_w": rows[-1]["grid_w"] if rows else None,
                    "max_discharge_a_seen": sorted({r["max_discharge_a"] for r in rows}),
                },
            )
    finally:
        for index, value in enumerate(original):
            link.write(PROGRAM_POWER + index, int(value))
        _emit(out, {"kind": "restored", "program_w": link.read(PROGRAM_POWER, 6), "t": time.time()})
        bms_handoff.testing_allow_register_writes(False)


def main(argv) -> None:
    out_path = "/tmp/tou_probe.jsonl"
    if "--out" in argv:
        index = argv.index("--out")
        out_path = argv[index + 1]
        argv = argv[:index] + argv[index + 2 :]
    if len(argv) < 2:
        raise SystemExit(__doc__)
    link = Link()
    with open(out_path, "a", encoding="utf-8") as out:
        if argv[0] == "watch":
            watch(link, float(argv[1]), out)
        elif argv[0] == "step":
            if bms_handoff.state().get("direct_register_writes_enabled"):
                raise SystemExit("Steuerung schreibt noch. Erst direct_register_writes_enabled auf false setzen.")
            step(link, [int(v) for v in argv[2:]], float(argv[1]), out)
        else:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
