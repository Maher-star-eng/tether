#!/usr/bin/env python3
"""The 30-minute fault-free flight on QEMU (FLIGHT-01, EVID-01 (b)): results/flight30-qemu.json.

The campaign's session plumbing, with no fault injected. After the system is back in GUEST and hovering
(the campaign's own "ready" test, 5 s of hover), a 1,800 s window (host monotonic clock) is observed.
Passes when every false-recovery count is 0: HAM restarts of flightctl, kicker CTL_DIED/HANG/OVERRUN/RECOVERED,
KICKS_WITHHELD, QMP WATCHDOG/RESET, ESC safe-state entries, and ESC mode changes of any kind.
Reported, no limit: the largest distance from (0,0,1) and tilt over the window, VM stalls over 100 ms and
command gaps of 5 or more host steps (EVID-02, PAUSE-01). QEMU/KVM nested in WSL2.
"""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "campaign"))
import run_campaign_qemu as camp

kh = camp.kh
Record = dict[str, Any]
LABEL = "QEMU/KVM nested in WSL2"
WINDOW_S = 1800
SEC = 1_000_000_000
KICKER_FAULT_EVENTS = ("CTL_DIED", "HANG", "OVERRUN", "RECOVERED", "KICKS_WITHHELD")


def count_false_recoveries(records: list[Record]) -> dict[str, int]:
    def n(src: str, *events: str) -> int:
        return sum(r.get("src") == src and r.get("event") in events for r in records)

    return {
        "ham_restarts_flightctl_START": n("flightctl", "START"),
        "kicker_CTL_DIED_HANG_OVERRUN_RECOVERED": n("kicker", "CTL_DIED", "HANG", "OVERRUN", "RECOVERED"),
        "kicker_KICKS_WITHHELD": n("kicker", "KICKS_WITHHELD"),
        "qmp_WATCHDOG": n("qmp", "WATCHDOG"),
        "qmp_RESET": n("qmp", "RESET"),
        "esc_safe_state_entries": sum(r.get("src") == "esc" and r.get("event") == "MODE" and r.get("to") == "SAFE"
                                      for r in records),
        "esc_mode_changes_any": n("esc", "MODE"),
    }


def check_flight(counts: dict[str, int], seconds: float) -> dict[str, bool]:
    checks = {f"{k}_is_0": v == 0 for k, v in counts.items()}
    checks[f"observed_the_full_{WINDOW_S}_s"] = seconds >= WINDOW_S
    return checks


def as_guest_pauses(diag: Record) -> Record:
    """No fault is injected here, so every command gap is a guest pause (the campaign's labeller says fault_gap)."""
    gaps = [{**g, "label": "guest_pause"} for g in diag["command_gaps_of_5_or_more_host_steps"]]
    return {**diag, "command_gaps_of_5_or_more_host_steps": gaps}


def pose_extremes(poses: list[Record]) -> Record:
    if not poses:
        return {"samples": 0, "max_dist_m": None, "max_tilt_deg": None}
    return {"samples": len(poses), "max_dist_m": round(max(p["dist_m"] for p in poses), 4),
            "max_tilt_deg": round(max(p["tilt_deg"] for p in poses), 3),
            "non_GUEST_samples": sum(p["mode"] != "GUEST" for p in poses)}


def execute(args: argparse.Namespace) -> int:
    out = Path(args.json)
    if out.exists():
        raise ValueError(f"{out} exists already")
    started = datetime.now(timezone.utc)
    versions = camp.installed_versions(args.sdp_version)
    raw = out.parent / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    err = None
    counts: dict[str, int] = {}
    observed = 0.0
    poses: list[Record] = []
    diag: Record = {"vm_stalls_over_100_ms": [], "command_gaps_of_5_or_more_host_steps": []}
    try:
        with camp.live_session(raw, 1) as run:
            run.records, run.poses = [], []
            t0 = time.monotonic_ns()
            run.start_window(t0 + 600 * SEC)  # one console deadline for the whole window, as the campaign does
            end = t0 + WINDOW_S * SEC
            next_note = t0 + 300 * SEC
            while time.monotonic_ns() < end:
                run.poll()
                now = time.monotonic_ns()
                run.console.deadline = now + camp.RETURN_LIMIT  # a quiet window is not "guest unavailable"
                if now >= next_note:
                    next_note += 300 * SEC
                    print(f"{(now - t0) / SEC:.0f} s: {count_false_recoveries(run.records)}", flush=True)
                time.sleep(0.05)
            run.poll()
            observed = (time.monotonic_ns() - t0) / SEC
            counts = count_false_recoveries(run.records)
            poses = run.poses
            diag = as_guest_pauses(camp.diagnostics(run.records, t0, time.monotonic_ns()))
    except (camp.GuestUnavailable, RuntimeError, OSError, KeyboardInterrupt) as exc:
        err = f"{type(exc).__name__}: {exc}"
    checks = check_flight(counts, observed) if counts else {"observed": False}
    ok = all(checks.values()) and err is None
    data = {"label": LABEL, "rules": "docs/decisions.md FLIGHT-01", **versions, "window_s_planned": WINDOW_S,
            "window_s_observed_host_clock": round(observed, 1), "started_utc": started.isoformat(),
            "ended_utc": datetime.now(timezone.utc).isoformat(), "aborted": err, "counts": counts, "checks": checks,
            "hover_over_the_window_reported_only": pose_extremes(poses), **diag, "pass": ok}
    camp.atomic_json(out, data)
    print(f"{out.name}: pass={ok} counts={counts}", flush=True)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", default=str(REPO / "results" / "flight30-qemu.json"))
    ap.add_argument("--sdp-version", default="8.0.6")
    try:
        return execute(ap.parse_args(argv))
    except ValueError as exc:
        ap.exit(2, f"flight30: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
