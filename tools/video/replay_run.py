#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Play a recorded QNX-in-QEMU run back into the live dashboard, in real time.

Input: the host simulator's event log and trajectory of one real run (tools/demo/run_demo_qemu.py keeps them
under results/raw/). Nothing is simulated here: the recorded plant states are written to a shared-memory
file and the recorded events are appended to a log, at their recorded spacing. The copies written for the
recorder carry this process's clock in t_mono_ns (the recorded value is kept in t_run_ns), so record_demo.py
can render the drone from the same timeline that the dashboard was captured on.
"""
from __future__ import annotations

import argparse
import json
import mmap
from pathlib import Path
import sys
import threading
import time
from typing import Any

_HERE = Path(__file__).resolve().parent
REPO_ROOT = _HERE.parents[1]
for _p in (REPO_ROOT / "host" / "dashboard", REPO_ROOT / "host" / "bridge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import abi  # noqa: E402
import dashboard  # noqa: E402

LABEL = "QNX 8.0 in QEMU/KVM nested in WSL2 (replay of a recorded run)"
SEC = 1_000_000_000
LEAD_BEFORE_ARM_NS = 4 * SEC
TAIL_AFTER_RESUME_NS = 6 * SEC


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Records with a t_mono_ns, in time order; a half-written last line is dropped."""
    out = []
    for line in Path(path).read_bytes().split(b"\n")[:-1]:
        if line.strip():
            rec = json.loads(line)
            if isinstance(rec, dict) and "t_mono_ns" in rec:
                out.append(rec)
    out.sort(key=lambda r: int(r["t_mono_ns"]))
    return out


def key_events(events: list[dict[str, Any]]) -> list[tuple[int, str, dict[str, Any]]]:
    """The 7 demo steps as (step, name, record); a step that never happened is left out."""
    def first(pred, after: int = 0):
        return next((e for e in events if e["t_mono_ns"] >= after and pred(e)), None)

    def is_(src: str, event: str, **match: Any):
        return lambda e: (e.get("src") == src and e.get("event") == event
                          and all(e.get(k) == v for k, v in match.items()))

    watchdog = first(is_("qmp", "WATCHDOG"))
    after_bite = watchdog["t_mono_ns"] if watchdog else None
    steps = [
        (1, "fly", first(is_("esc", "MODE", to="GUEST"))),
        (2, "crash, HAM restarts flightctl", first(is_("flightctl", "FAULT_RX", fault=1))),
        (3, "hang, kicker and HAM restart flightctl", first(is_("flightctl", "FAULT_RX", fault=2))),
        (4, "whole-guest stall", first(is_("seu-inject", "STALL_BEGIN"))),
        (5, "watchdog bite, safe descent", watchdog),
        (6, "reboot, last reset: WATCHDOG",
         None if after_bite is None else first(lambda e: e.get("event") == "BOOT_CAUSE", after_bite)),
        (7, "resume", None if after_bite is None else first(is_("esc", "MODE", to="GUEST"), after_bite)),
    ]
    return [(n, name, rec) for n, name, rec in steps if rec is not None]


def window(events: list[dict[str, Any]], traj: list[dict[str, Any]]) -> tuple[int, int]:
    """From a few seconds before the first arming to a few seconds after the last step."""
    steps = key_events(events)
    if not steps:
        raise ValueError("no demo step in the event log")
    start = max(traj[0]["t_mono_ns"], steps[0][2]["t_mono_ns"] - LEAD_BEFORE_ARM_NS)
    end = min(traj[-1]["t_mono_ns"], steps[-1][2]["t_mono_ns"] + TAIL_AFTER_RESUME_NS)
    return start, end


def state_of(sample: dict[str, Any], previous: dict[str, Any] | None) -> abi.State:
    q = sample["qpos"]
    vel = (0.0, 0.0, 0.0)
    if previous is not None and sample["sim_time_ns"] > previous["sim_time_ns"]:
        dt = (sample["sim_time_ns"] - previous["sim_time_ns"]) / SEC
        vel = tuple((q[i] - previous["qpos"][i]) / dt for i in range(3))
    return abi.State(sim_time_ns=sample["sim_time_ns"], pos=tuple(q[0:3]), quat=tuple(q[3:7]), vel=vel)


def relabel(record: dict[str, Any], new_t_ns: int) -> dict[str, Any]:
    out = dict(record, t_mono_ns=new_t_ns, t_run_ns=record["t_mono_ns"])
    if out.get("event") == "STATS":
        out["label"] = LABEL
    return out


def timeline(events: list[dict[str, Any]], traj: list[dict[str, Any]], start: int, end: int):
    """(offset from start, "event" | "traj", record) in order; earlier events come first, at offset 0."""
    items = [(max(0, e["t_mono_ns"] - start), "event", e) for e in events if e["t_mono_ns"] <= end]
    items += [(t["t_mono_ns"] - start, "traj", t) for t in traj if start <= t["t_mono_ns"] <= end]
    items.sort(key=lambda x: (x[0], x[2]["t_mono_ns"]))
    return items


def replay(events_in: Path, traj_in: Path, shm: Path, port: int, log_out: Path, traj_out: Path,
           json_out: Path, lead_in_s: float) -> int:
    events, traj = read_jsonl(events_in), read_jsonl(traj_in)
    if not traj:
        raise ValueError("empty trajectory")
    start, end = window(events, traj)
    shm.write_bytes(bytes(abi.SHM_MIN))
    log_out.write_bytes(b"")
    with open(shm, "r+b") as fh, mmap.mmap(fh.fileno(), 0) as mm:
        bridge = abi.Bridge(mm)
        bridge.init_header()
        server = dashboard.create_server(shm, log_out, port=port)
        server.hub.start()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            time.sleep(lead_in_s)
            zero = time.perf_counter_ns()
            previous = None
            with open(log_out, "ab") as log, open(traj_out, "w", encoding="utf-8") as tout:
                for offset, kind, rec in timeline(events, traj, start, end):
                    wait = zero + offset - time.perf_counter_ns()
                    if wait > 0:
                        time.sleep(wait / SEC)
                    out = relabel(rec, zero + offset if kind == "traj" or offset else zero)
                    if kind == "event":
                        log.write(json.dumps(out, separators=(",", ":")).encode() + b"\n")
                        log.flush()
                    else:
                        bridge.write_state(state_of(rec, previous))
                        previous = rec
                        tout.write(json.dumps(out, separators=(",", ":")) + "\n")
            time.sleep(1.0)
        finally:
            server.shutdown()
            server.server_close()
            server.hub.stop()
            bridge.release()
    json_out.write_text(json.dumps({"label": LABEL, "replayed_s": round((end - start) / SEC, 3)}) + "\n",
                        encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--events", type=Path, required=True)
    ap.add_argument("--traj", type=Path, required=True)
    ap.add_argument("--shm", type=Path, required=True)
    ap.add_argument("--dashboard", type=int, required=True)
    ap.add_argument("--log", type=Path, required=True)
    ap.add_argument("--record-traj", type=Path, required=True)
    ap.add_argument("--json", type=Path, required=True)
    ap.add_argument("--lead-in", type=float, default=4.0)
    args = ap.parse_args(argv)
    return replay(args.events, args.traj, args.shm, args.dashboard, args.log, args.record_traj,
                  args.json, args.lead_in)


if __name__ == "__main__":
    sys.exit(main())
