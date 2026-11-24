#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host side of kill test (b): 1 kHz state frames into the shared memory, guest echoes back.

Writes a bridge header, then a state frame every period (sim_time_ns = host monotonic time).
The guest (tools/killtest/shm-pingpong.c) puts the host frame number it saw into
cmd.heartbeat, so the host measures the echo latency of each frame. With polling on both
sides this latency is dominated by the two polling periods; it is a QEMU/KVM number.

Usage: python3 tools/killtest/shm_pingpong.py [--shm /dev/shm/tether] [--seconds 60]
"""
from __future__ import annotations

import argparse
import json
import mmap
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "host" / "bridge"))
import abi  # noqa: E402

RING = 8192

# High-resolution monotonic clock: CLOCK_MONOTONIC on Linux, QueryPerformanceCounter on Windows
# (time.monotonic_ns() ticks only every ~15.6 ms on Windows).
clock_ns = time.perf_counter_ns


def percentile(sorted_vals: list[int], p: float) -> int | None:
    if not sorted_vals:
        return None
    k = min(len(sorted_vals) - 1, max(0, int(round(p / 100.0 * len(sorted_vals) + 0.5)) - 1))
    return sorted_vals[k]


def run(shm: str, seconds: float, period_us: int) -> dict:
    size = os.path.getsize(shm)
    if size < abi.SHM_MIN:
        raise SystemExit(f"{shm} is {size} bytes, need at least {abi.SHM_MIN}")
    with open(shm, "r+b") as f:
        mm = mmap.mmap(f.fileno(), size)
    br = abi.Bridge(mm)
    br.init_header()

    period_ns = period_us * 1000
    sent_at = [0] * RING          # host monotonic ns at which frame n was written (n % RING)
    sent_frame = [0] * RING
    echo_ns: list[int] = []
    late_ns: list[int] = []
    frame = 0
    cmd_updates = 0
    last_cmd_seq = 0
    last_echo = 0
    first_cmd_ns = None
    last_cmd_ns = None

    start = clock_ns()
    deadline = start
    end = start + int(seconds * 1e9)
    while True:
        deadline += period_ns
        now = clock_ns()
        if deadline > now:
            time.sleep((deadline - now) / 1e9)
        now = clock_ns()
        if now >= end:
            break
        late_ns.append(max(0, now - deadline))

        frame += 1
        sent_at[frame % RING] = now
        sent_frame[frame % RING] = frame
        br.write_state(abi.State(sim_time_ns=now))

        got = br.read_cmd()
        if got is not None and got[1] != last_cmd_seq:
            cmd, last_cmd_seq = got
            cmd_updates += 1
            t = clock_ns()
            first_cmd_ns = first_cmd_ns or t
            last_cmd_ns = t
            echoed = cmd.heartbeat
            if echoed != last_echo and echoed > 0 and sent_frame[echoed % RING] == echoed:
                echo_ns.append(t - sent_at[echoed % RING])
            last_echo = echoed

    br.release()
    mm.close()

    echo_ns.sort()
    late_ns.sort()
    guest_rate = None
    if first_cmd_ns is not None and last_cmd_ns is not None and last_cmd_ns > first_cmd_ns:
        guest_rate = (cmd_updates - 1) / ((last_cmd_ns - first_cmd_ns) / 1e9)
    return {
        "tool": "shm_pingpong.py",
        "label": "QEMU/KVM host side; echo latency includes both polling periods",
        "period_us": period_us,
        "frames_written": frame,
        "guest_cmd_updates_seen": cmd_updates,
        "guest_update_rate_hz": None if guest_rate is None else round(guest_rate, 1),
        "frames_echoed": len(echo_ns),
        "echo_ns_p50": percentile(echo_ns, 50),
        "echo_ns_p99": percentile(echo_ns, 99),
        "echo_ns_max": echo_ns[-1] if echo_ns else None,
        "host_late_ns_p99": percentile(late_ns, 99),
        "host_late_ns_max": late_ns[-1] if late_ns else None,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--shm", default="/dev/shm/tether")
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--period-us", type=int, default=1000)
    p.add_argument("--json", help="also write the summary to this file")
    args = p.parse_args(argv)
    summary = run(args.shm, args.seconds, args.period_us)
    text = json.dumps(summary)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
