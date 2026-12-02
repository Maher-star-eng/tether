#!/usr/bin/env python3
"""Kill test (b), scripted: a 1 kHz host<->guest exchange through ivshmem BAR2, by polling.

Follows docs/gates/2026-11-28.md section (b). Boots the image through scripts/run-qemu.sh (ivshmem-plain),
reads the QNX clock tick with `clock-tick`, then does two runs on the same boot:

  1. `./shm-pingpong -s SECONDS`          default priority
  2. `./shm-pingpong -s SECONDS -r 50`    SCHED_FIFO priority 50

For each run the host side (tools/killtest/shm_pingpong.py) is started first in its own process, because
it writes the bridge header; the guest starts about 1.5 s later and runs for SECONDS, inside the host's
window (SECONDS + 10). Pass thresholds are the ones Maher confirmed on 2026-12-02 (gate file):

  host_frames_missed / host_frames_seen   <= 1 %
  host guest_update_rate_hz                >= 990
  host echo_ns_p99                         <  5 ms
  guest wake_late_p99_ns_le                <  1 ms

Nothing is loosened here: a failed check is reported as a failure. Timings are "QEMU/KVM nested in WSL2"
numbers: comparisons, not benchmarks. Build first: `make -C tools/killtest`, then `./tether build`.
Exit code 0 only if every check of both runs passes.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "envcheck"))
from qnx_boot_check import Console  # noqa: E402

HOST_TOOL = REPO / "tools" / "killtest" / "shm_pingpong.py"

THRESHOLDS = {
    "host_frames_missed_over_seen_max": 0.01,
    "guest_update_rate_hz_min": 990.0,
    "echo_ns_p99_max_exclusive": 5_000_000,
    "wake_late_p99_ns_max_exclusive": 1_000_000,
}


def json_line(text: str, tool: str) -> dict[str, Any] | None:
    """The last JSON line of `text` whose "tool" field is `tool`."""
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{") and f'"tool":"{tool}"' in line.replace(" ", ""):
            try:
                found = json.loads(line)
            except ValueError:
                pass
    return found


def evaluate(guest: dict[str, Any] | None, host: dict[str, Any] | None) -> tuple[dict[str, bool], dict[str, Any]]:
    """The four checks of the gate file, plus the numbers they use."""
    checks = {"host_frames_missed": False, "guest_update_rate": False, "echo_p99": False, "wake_late_p99": False}
    metrics: dict[str, Any] = {}
    if guest:
        seen, missed = guest["host_frames_seen"], guest["host_frames_missed"]
        metrics["host_frames_seen"] = seen
        metrics["host_frames_missed"] = missed
        metrics["host_frames_missed_over_seen"] = round(missed / seen, 6) if seen else None
        metrics["host_frames_missed_over_seen_plus_missed"] = round(missed / (seen + missed), 6) if seen + missed else None
        metrics["wake_late_p50_ns_le"] = guest["wake_late_p50_ns_le"]
        metrics["wake_late_p99_ns_le"] = guest["wake_late_p99_ns_le"]
        metrics["wake_late_p999_ns_le"] = guest["wake_late_p999_ns_le"]
        metrics["wake_late_max_ns"] = guest["wake_late_max_ns"]
        metrics["seq_read_busy"] = guest["seq_read_busy"]
        metrics["guest_cycles"] = guest["cycles"]
        metrics["guest_elapsed_ns"] = guest["elapsed_ns"]
        checks["host_frames_missed"] = bool(seen) and missed / seen <= THRESHOLDS["host_frames_missed_over_seen_max"]
        checks["wake_late_p99"] = guest["wake_late_p99_ns_le"] < THRESHOLDS["wake_late_p99_ns_max_exclusive"]
    if host:
        for key in ("frames_written", "guest_cmd_updates_seen", "guest_update_rate_hz", "frames_echoed", "echo_ns_p50",
                    "echo_ns_p99", "echo_ns_max", "host_late_ns_p99", "host_late_ns_max"):
            metrics[key] = host.get(key)
        rate, echo99 = host.get("guest_update_rate_hz"), host.get("echo_ns_p99")
        checks["guest_update_rate"] = rate is not None and rate >= THRESHOLDS["guest_update_rate_hz_min"]
        checks["echo_p99"] = echo99 is not None and echo99 < THRESHOLDS["echo_ns_p99_max_exclusive"]
    return checks, metrics


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-killtest-b.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-killtest-b")
    ap.add_argument("--seconds", type=int, default=60, help="guest run length (the host runs 10 s longer)")
    ap.add_argument("--json", default=str(REPO / "results" / "killtest-b.json"))
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="serial transcript and host output (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)

    raw_dir = Path(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = Console(proc)

    runs: dict[str, Any] = {}
    run_specs = [("default_priority", ""), ("fifo_50", " -r 50")]
    clock: dict[str, Any] | None = None
    uname = ""
    aborted = None
    try:
        if console.wait_for(r"Startup complete", 0, args.boot_timeout) is None:
            raise RuntimeError("the guest did not finish its start-up")
        console.send("\n")
        time.sleep(1.0)
        uname = console.run("uname -a")[0]
        console.run("cd /system/bin")
        out, status = console.run("./clock-tick")
        clock = json_line(out, "clock-tick")
        print("clock-tick:", clock if clock else f"no result (exit {status}): {out!r}")

        for name, extra in run_specs:
            host_json = raw_dir / f"killtest-b-host-{name}.json"
            if host_json.exists():
                host_json.unlink()
            host = subprocess.Popen(
                [sys.executable, str(HOST_TOOL), "--shm", args.shm, "--seconds", str(args.seconds + 10),
                 "--json", str(host_json)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(1.5)  # the host writes the bridge header first
            if host.poll() is not None:
                runs[name] = {"error": "the host side exited early", "host_output": host.communicate()[0]}
                continue
            cmd = f"./shm-pingpong -s {args.seconds}{extra}"
            print(f"run {name}: guest `{cmd}` ...", flush=True)
            t0 = time.monotonic()
            out, status = console.run(cmd, timeout=args.seconds + 90)
            guest_wall_s = round(time.monotonic() - t0, 1)
            guest = json_line(out, "shm-pingpong")
            if status != "0" or guest is None:
                host.terminate()
            try:
                host_out = host.communicate(timeout=args.seconds + 60)[0]
            except subprocess.TimeoutExpired:
                host.kill()
                host_out = host.communicate()[0]
            host_summary = json_line(host_out, "shm_pingpong.py")
            checks, metrics = evaluate(guest, host_summary)
            runs[name] = {
                "guest_command": cmd,
                "guest_exit": status,
                "guest_wall_s": guest_wall_s,
                "guest_output": out,
                "guest_summary": guest,
                "host_summary": host_summary,
                "metrics": metrics,
                "checks": checks,
                "pass": all(checks.values()),
            }
            print(f"run {name}: " + ", ".join(f"{k}={'PASS' if v else 'FAIL'}" for k, v in checks.items()), flush=True)
    except (RuntimeError, IndexError, KeyError) as err:  # keep the evidence gathered so far
        aborted = repr(err)
    finally:
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / "killtest-b-serial.txt").write_text(console.text(), encoding="utf-8")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": uname,
        "qnx_clock": clock,
        "thresholds": THRESHOLDS,
        "threshold_note": "confirmed by Maher on 2026-12-02 (docs/gates/2026-11-28.md); not loosened",
        "period_us": 1000,
        "guest_seconds_per_run": args.seconds,
        "timing_note": "QEMU/KVM nested in WSL2; one boot, one run each, comparisons only; echo latency includes both polling periods",
        "runs": runs,
        "aborted": aborted,
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    result["pass"] = (aborted is None and len(runs) == len(run_specs) and all(r.get("pass") for r in runs.values()))
    text = json.dumps(result, indent=2)
    for private in (str(REPO), str(Path.home())):  # keep local paths and the user name out of results
        text = text.replace(private, "<repo>" if private == str(REPO) else "~")
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    for name, r in runs.items():
        print(name, "PASS" if r.get("pass") else "FAIL", json.dumps(r.get("metrics", {})))
    print("overall:", "PASS" if result["pass"] else "FAIL")
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
