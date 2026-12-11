#!/usr/bin/env python3
"""tether-latency on QEMU (LAT-01): six conditions on one boot, results/tether-latency.json.

Conditions: idle, host stress, guest stress, each with the timer thread unpinned and pinned to CPU 1.
60 s at 1 kHz each. Every number is on the guest CLOCK_MONOTONIC (one clock, never mixed with the host's).
There are no pass limits ("comparisons only"). A condition passes when it reports at least 59,000 samples.
QEMU/KVM nested in WSL2.
"""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "campaign"))
import run_campaign_qemu as camp

kh = camp.kh
LABEL = "QEMU/KVM nested in WSL2"
SECONDS = 60
MIN_SAMPLES = 59_000
PIN_CPU = 1
GUEST_STRESS_THREADS = 4
HOST_STRESS_PROCESSES = 20
CONDITIONS = [
    {"name": f"{load}_{pin}", "load": load, "pinned": pin == "pinned"}
    for load in ("idle", "host_stress", "guest_stress") for pin in ("unpinned", "pinned")
]
STAT_KEYS = ("min_us", "avg_us", "p50_us", "p99_us", "p99_9_us", "max_us")


def tool_command(cond: dict[str, Any]) -> str:
    cmd = f"./tether-latency -p 1000 -d {SECONDS} -P 100"
    if cond["pinned"]:
        cmd += f" -c {PIN_CPU}"
    if cond["load"] == "guest_stress":
        cmd += f" -s {GUEST_STRESS_THREADS} -S 10"
    return cmd


def json_line(text: str) -> dict[str, Any] | None:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and '"tether-latency"' in line:
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def check_condition(cond: dict[str, Any], result: dict[str, Any] | None) -> dict[str, bool]:
    expected_cpu = PIN_CPU if cond["pinned"] else -1
    expected_stress = GUEST_STRESS_THREADS if cond["load"] == "guest_stress" else 0
    r = result or {}
    return {
        "reported": result is not None,
        f"at_least_{MIN_SAMPLES}_samples": r.get("samples", 0) >= MIN_SAMPLES,
        "period_1000_us": r.get("period_us") == 1000,
        "pinning_as_asked": r.get("cpu") == expected_cpu,
        "guest_stress_as_asked": r.get("stress_threads") == expected_stress,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if r["result"] is not None]
    return {
        "conditions": len(rows), "passed": sum(r["outcome"] == "pass" for r in rows),
        "pass": len(rows) == len(CONDITIONS) and all(r["outcome"] == "pass" for r in rows),
        "over_100ms_total": sum(r["result"].get("over_100ms", 0) for r in done),
    }


class HostStress:
    """Busy-loop processes on the WSL host (stress-ng is not installed), stopped when the block ends."""

    def __init__(self, n: int) -> None:
        self.n, self.procs = n, []

    def __enter__(self) -> "HostStress":
        self.procs = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(self.n)]
        time.sleep(2.0)
        return self

    def __exit__(self, *_exc: object) -> None:
        for p in self.procs:
            p.kill()
        for p in self.procs:
            p.wait()


@contextmanager
def vm_session(timeout: float):
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="tether-latency-")))
        shm_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm", prefix="tether-latency-")))
        shm, qmp = str(shm_dir / "bridge"), str(work / "qmp.sock")
        with open(shm, "xb") as f:
            f.truncate(4 * 1024 * 1024)
        fresh = work / "image"
        kh.fcq.fresh_image(Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image")), fresh)
        env = dict(os.environ, TETHER_IMAGE_DIR=str(fresh), TETHER_QMP=qmp, TETHER_SHM=shm,
                   TETHER_SHM_SIZE="4M", TETHER_SMP="2")
        proc = subprocess.Popen([sys.executable, str(REPO / "tools" / "campaign" / "run_campaign_qemu.py"), "_vm",
                                 str(os.getpid())], cwd=REPO, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, start_new_session=True)
        console = kh.TimedConsole(proc)
        stack.callback(camp.stop_process, proc, console)
        if console.wait_for("Startup complete", 0, timeout) is None:
            raise RuntimeError("the guest did not finish its start-up")
        yield console


def execute(args: argparse.Namespace) -> int:
    out = Path(args.json)
    if out.exists():
        raise ValueError(f"{out} exists already")
    started = datetime.now(timezone.utc)
    versions = camp.installed_versions(args.sdp_version)
    rows: list[dict[str, Any]] = []
    uname = clock = None
    aborted = None
    try:
        with vm_session(args.boot_timeout) as console:
            console.send("\n")
            time.sleep(1.0)
            uname = console.run("uname -a")[0]
            console.run("cd /system/bin")
            clock = console.run("./clock-tick")[0]
            for cond in CONDITIONS:
                cmd = tool_command(cond)
                print(f"{cond['name']}: {cmd}", flush=True)
                t0 = time.monotonic()
                if cond["load"] == "host_stress":
                    with HostStress(HOST_STRESS_PROCESSES):
                        text, status = console.run(cmd, SECONDS + 60)
                else:
                    text, status = console.run(cmd, SECONDS + 60)
                result = json_line(text)
                checks = check_condition(cond, result)
                outcome = "pass" if all(checks.values()) else "fail"
                rows.append({**cond, "command": cmd, "exit_status": status, "wall_s_host": round(time.monotonic() - t0, 1),
                             "result": result, "checks": checks, "outcome": outcome, "output_tail": text[-300:]})
                print(f"  {outcome}: {json.dumps({k: (result or {}).get(k) for k in ('samples', *STAT_KEYS, 'over_1ms', 'over_100ms')})}",
                      flush=True)
    except (RuntimeError, OSError) as exc:
        aborted = f"{type(exc).__name__}: {exc}"
    summary = summarize(rows)
    data = {"label": LABEL, "tool": "tether-latency", "rules": "docs/decisions.md LAT-01", **versions,
            "seconds_per_condition": SECONDS, "clock": "guest CLOCK_MONOTONIC (all numbers)",
            "host_stress": f"{HOST_STRESS_PROCESSES} busy-loop processes (stress-ng not installed)",
            "guest_stress": f"{GUEST_STRESS_THREADS} busy SCHED_RR threads at priority 10; timer thread SCHED_FIFO 100",
            "started_utc": started.isoformat(), "ended_utc": datetime.now(timezone.utc).isoformat(),
            "uname": uname, "clock_tick": clock, "aborted": aborted, **summary,
            "pass": summary["pass"] and aborted is None, "results": rows}
    camp.atomic_json(out, data)
    print(f"{out.name}: {summary['passed']} of {len(CONDITIONS)} conditions reported", flush=True)
    return 0 if data["pass"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", default=str(REPO / "results" / "tether-latency.json"))
    ap.add_argument("--sdp-version", default="8.0.6")
    ap.add_argument("--boot-timeout", type=float, default=300.0)
    try:
        return execute(ap.parse_args(argv))
    except ValueError as exc:
        ap.exit(2, f"tether-latency: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
