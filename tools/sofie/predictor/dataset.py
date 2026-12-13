"""Turn a campaign's event log into labelled feature windows (docs/decisions.md SOFIE-03).

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any, Iterable

import numpy as np

SEC = 1_000_000_000
BASE = ("cpu_permille", "passes", "passes_at_low_prio", "frames", "timeouts", "max_interarrival_us")
NAMES = tuple(BASE) + tuple(f"mean10_{n}" for n in BASE)
HISTORY = 10
SLOPE_WINDOWS = 5  # SOFIE-04: each of the 12 values minus its value this many windows earlier
SLOPE_NAMES = NAMES + tuple(f"slope5_{n}" for n in NAMES)
AFTER_DETECTION_NS = SEC
# FAULT_RX codes of include/tether_fault.h; a crash is not a deadline miss.
FAULT_KIND = {2: "hang", 3: "overrun", 5: "creep-overrun"}
DETECTOR = {"hang": [("kicker", "HANG")], "overrun": [("kicker", "OVERRUN")], "stall": [("qmp", "WATCHDOG")],
            "creep-overrun": [("kicker", "OVERRUN")], "creep-stall": [("qmp", "WATCHDOG")]}


def read_events(path: Path) -> list[dict[str, Any]]:
    """The records of a simulator log that this module needs, in log order."""
    wanted = {("flightctl", "FEATURES"), ("flightctl", "START"), ("flightctl", "FAULT_RX"),
              ("seu-inject", "STALL_BEGIN"), ("kicker", "HANG"), ("kicker", "OVERRUN"), ("qmp", "WATCHDOG")}
    out = []
    with path.open("rb") as f:
        for line in f:
            if not line.endswith(b"\n") or b'"qpos"' in line:
                continue
            r = json.loads(line)
            if (r.get("src"), r.get("event")) in wanted:
                out.append(r)
    return out


def deadline_faults(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """[{kind, fault_id, onset, detection}] in order; detection is None if none followed before the next fault."""
    faults: list[dict[str, Any]] = []
    for r in sorted(records, key=lambda x: x["t_mono_ns"]):
        src, event, t = r.get("src"), r.get("event"), r["t_mono_ns"]
        if event == "FAULT_RX" and r.get("fault") in FAULT_KIND:
            faults.append({"kind": FAULT_KIND[r["fault"]], "fault_id": r.get("fault_id"), "onset": t, "detection": None})
        elif event == "STALL_BEGIN":
            faults.append({"kind": "creep-stall" if "ramp_ms" in r else "stall", "fault_id": r.get("fault_id"), "onset": t, "detection": None})
        elif faults and faults[-1]["detection"] is None and (src, event) in DETECTOR[faults[-1]["kind"]]:
            faults[-1]["detection"] = t
    return faults


class History:
    """The current window and the means of the last 10 windows of the same controller process.

    With slopes, also the change of those 12 values since 5 windows earlier (since the process's first
    window while it has fewer)."""

    def __init__(self, slopes: bool = False) -> None:
        self.q: deque[list[float]] = deque(maxlen=HISTORY)
        self.past: deque[list[float]] | None = deque(maxlen=SLOPE_WINDOWS + 1) if slopes else None

    def reset(self) -> None:
        self.q.clear()
        if self.past is not None:
            self.past.clear()

    def push(self, window: dict[str, Any]) -> list[float]:
        cur = [float(window[n]) for n in BASE]
        self.q.append(cur)
        means = [sum(col) / len(self.q) for col in zip(*self.q)]
        if self.past is None:
            return cur + means
        self.past.append(cur + means)
        return cur + means + [a - b for a, b in zip(self.past[-1], self.past[0])]


def build(records: Iterable[dict[str, Any]], slopes: bool = False) -> dict[str, Any]:
    """Arrays x (n, 12; 24 with slopes), y (0/1), use (False = left out), t (host ns), plus the deadline faults."""
    records = list(records)
    faults = [f for f in deadline_faults(records) if f["detection"] is not None]
    xs, ts, hist = [], [], History(slopes)
    for r in sorted(records, key=lambda x: x["t_mono_ns"]):
        if r.get("src") != "flightctl":
            continue
        if r["event"] == "START":
            hist.reset()
        elif r["event"] == "FEATURES":
            xs.append(hist.push(r))
            ts.append(r["t_mono_ns"])
    t = np.asarray(ts, np.int64)
    y = np.zeros(len(t), np.int8)
    use = np.ones(len(t), bool)
    for f in faults:
        pos = (t >= f["onset"]) & (t < f["detection"])
        y[pos] = 1
        use[(t >= f["detection"]) & (t < f["detection"] + AFTER_DETECTION_NS)] = False
    use |= y == 1
    x = np.asarray(xs, np.float32).reshape(len(t), len(SLOPE_NAMES if slopes else NAMES))
    return {"x": x, "y": y, "use": use, "t": t, "faults": faults}
