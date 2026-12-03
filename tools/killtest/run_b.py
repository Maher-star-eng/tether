#!/usr/bin/env python3
"""Kill test (b), scripted: a polled host<->guest exchange through ivshmem BAR2.

Follows docs/gates/2026-11-28.md section (b). Boots the image through scripts/run-qemu.sh (ivshmem-plain),
reads the QNX clock tick with `clock-tick`, then does the runs of one profile on the same boot. For each
run the host side (tools/killtest/shm_pingpong.py) is started first in its own process, because it writes
the bridge header; the guest starts about 1.5 s later and runs for SECONDS, inside the host's window
(SECONDS + 10).

Profiles:
  1khz   (2026-12-02, results/killtest-b.json): 1 kHz both sides; default priority, then SCHED_FIFO 50.
         Both runs decide. Limits confirmed by Maher on 2026-12-02: missed/seen <= 1 %, guest answers
         >= 990 Hz, echo p99 < 5 ms, guest wake-up lateness p99 < 1 ms.
  500hz  (results/killtest-b-500hz.json): three runs.
         gate_500hz_fifo50     -p 2000 -r 50, host period 2000 us. This run alone decides.
         record_500hz_default  -p 2000,       host period 2000 us. Recorded only.
         diag_1khz_fifo50      -p 1000 -r 50, host period 1000 us. Diagnostic, not a gate run: it tests
                               the phase-slip explanation of the 1 kHz failure.
         Limits of the 500 Hz runs, fixed by Maher before the run: missed/seen <= 1 %, guest answers
         >= 495 Hz, echo p99 < 10 ms, guest wake-up lateness p99 < 2 ms. For the diagnostic run the 1 kHz
         limits are shown for reference only.

  500hz-data (results/killtest-b-500hz-data.json): the data-driven loop, used because the 500hz gate run
         failed. -p 2000 -d 1000: poll every 1000 us, answer only a new frame, deadline miss after 4000 us
         without one. Two runs: SCHED_FIFO 50 (decides), default priority (recorded). Same four limits; the
         missed share counts skipped frames plus deadline misses.

Phase-slip rule, fixed before the run: d = (host frame number read) - (last frame number seen), per guest
cycle. CONFIRMED if at least 90 % of skip cycles (d >= 2) have a repeat (d = 0) as previous or next
cycle, REJECTED otherwise; with no skip cycle at all the rule is NOT TESTABLE. The verdict is taken from
diag_1khz_fifo50.

Nothing is loosened here: a failed check is reported as a failure. Timings are "QEMU/KVM nested in WSL2"
numbers: comparisons, not benchmarks. Build first: `make -C tools/killtest`, then `./tether build`.
Exit code 0 only if every deciding run passes all its checks.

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
from typing import Any, NamedTuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "envcheck"))
from qnx_boot_check import Console  # noqa: E402

HOST_TOOL = REPO / "tools" / "killtest" / "shm_pingpong.py"

THRESHOLDS = {  # 1 kHz
    "host_frames_missed_over_seen_max": 0.01,
    "guest_update_rate_hz_min": 990.0,
    "echo_ns_p99_max_exclusive": 5_000_000,
    "wake_late_p99_ns_max_exclusive": 1_000_000,
}
THRESHOLDS_500HZ = {
    "host_frames_missed_over_seen_max": 0.01,
    "guest_update_rate_hz_min": 495.0,
    "echo_ns_p99_max_exclusive": 10_000_000,
    "wake_late_p99_ns_max_exclusive": 2_000_000,
}


class Run(NamedTuple):
    name: str
    guest_args: str          # appended to "./shm-pingpong -s SECONDS"
    host_period_us: int
    limits: dict[str, float]
    decides: bool
    role: str


PROFILES: dict[str, dict[str, Any]] = {
    "1khz": {
        "runs": [
            Run("default_priority", "", 1000, THRESHOLDS, True, "gate"),
            Run("fifo_50", " -r 50", 1000, THRESHOLDS, True, "gate"),
        ],
        "stem": "killtest-b",
        "slip_run": None,
        "threshold_note": "confirmed by Maher on 2026-12-02 (docs/gates/2026-11-28.md); not loosened",
    },
    "500hz": {
        "runs": [
            Run("gate_500hz_fifo50", " -p 2000 -r 50", 2000, THRESHOLDS_500HZ, True,
                "gate run: this run alone decides"),
            Run("record_500hz_default", " -p 2000", 2000, THRESHOLDS_500HZ, False, "recorded only"),
            Run("diag_1khz_fifo50", " -p 1000 -r 50", 1000, THRESHOLDS, False,
                "diagnostic only, not a gate run; the 1 kHz limits are shown for reference"),
        ],
        "stem": "killtest-b-500hz",
        "slip_run": "diag_1khz_fifo50",
        "threshold_note": "500 Hz limits fixed by Maher before the run (relayed by the 'Tether plan review' "
                          "session); not loosened",
    },
    "500hz-data": {
        "runs": [
            Run("gate_500hz_data_fifo50", " -p 2000 -d 1000 -r 50", 2000, THRESHOLDS_500HZ, True,
                "gate run: this run alone decides"),
            Run("record_500hz_data_default", " -p 2000 -d 1000", 2000, THRESHOLDS_500HZ, False, "recorded only"),
        ],
        "stem": "killtest-b-500hz-data",
        "slip_run": None,
        "threshold_note": "same 500 Hz limits as results/killtest-b-500hz.json; missed share counts skipped "
                          "frames plus deadline misses; definitions written in the gate file before the run",
    },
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


def evaluate(guest: dict[str, Any] | None, host: dict[str, Any] | None,
             limits: dict[str, float] = THRESHOLDS) -> tuple[dict[str, bool], dict[str, Any]]:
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
        timeouts = guest.get("deadline_misses", 0)  # 0 outside data-driven mode
        if guest.get("poll_us"):
            metrics["deadline_misses"] = timeouts
            metrics["missed_plus_deadline_misses_over_seen"] = round((missed + timeouts) / seen, 6) if seen else None
        checks["host_frames_missed"] = (bool(seen) and
                                        (missed + timeouts) / seen <= limits["host_frames_missed_over_seen_max"])
        checks["wake_late_p99"] = guest["wake_late_p99_ns_le"] < limits["wake_late_p99_ns_max_exclusive"]
    if host:
        for key in ("frames_written", "guest_cmd_updates_seen", "guest_update_rate_hz", "frames_echoed", "echo_ns_p50",
                    "echo_ns_p99", "echo_ns_max", "host_late_ns_p99", "host_late_ns_max"):
            metrics[key] = host.get(key)
        rate, echo99 = host.get("guest_update_rate_hz"), host.get("echo_ns_p99")
        checks["guest_update_rate"] = rate is not None and rate >= limits["guest_update_rate_hz_min"]
        checks["echo_p99"] = echo99 is not None and echo99 < limits["echo_ns_p99_max_exclusive"]
    return checks, metrics


def phase_slip(guest: dict[str, Any]) -> dict[str, Any]:
    """Apply the phase-slip rule (module docstring) to one guest summary."""
    skips, next_to_repeat = guest["skip_cycles"], guest["skip_cycles_next_to_repeat"]
    cycles_with_d = sum(guest["d_hist"].values())
    p_repeat = guest["d_hist"]["0"] / cycles_with_d if cycles_with_d else None
    if not skips:
        verdict = "NOT TESTABLE (no skip cycles)"
    else:
        verdict = "CONFIRMED" if next_to_repeat * 10 >= skips * 9 else "REJECTED"
    return {
        "d_hist": guest["d_hist"],
        "d_busy": guest.get("d_busy"),
        "d_none": guest.get("d_none"),
        "skip_cycles": skips,
        "skip_cycles_next_to_repeat": next_to_repeat,
        "fraction_next_to_repeat": round(next_to_repeat / skips, 4) if skips else None,
        # Context only, not part of the rule: the share expected if repeats fell independently of skips.
        "fraction_expected_if_independent": None if p_repeat is None else round(1 - (1 - p_repeat) ** 2, 4),
        "verdict": verdict,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--profile", choices=sorted(PROFILES), default="500hz")
    ap.add_argument("--qmp", default="/tmp/tether-qmp-killtest-b.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-killtest-b")
    ap.add_argument("--seconds", type=int, default=60, help="guest run length (the host runs 10 s longer)")
    ap.add_argument("--json", help="result file (default: results/<profile stem>.json)")
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="serial transcript and host output (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    profile = PROFILES[args.profile]
    run_specs: list[Run] = profile["runs"]
    stem: str = profile["stem"]
    out_path = Path(args.json) if args.json else REPO / "results" / f"{stem}.json"
    if out_path.exists():
        ap.error(f"{out_path} exists; a recorded run is not overwritten (move it away or pass --json)")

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
    commit = subprocess.run(["git", "-C", str(REPO), "log", "-1", "--format=%h"], capture_output=True,
                            text=True).stdout.strip()
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = Console(proc)

    runs: dict[str, Any] = {}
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

        for spec in run_specs:
            host_json = raw_dir / f"{stem}-host-{spec.name}.json"
            if host_json.exists():
                host_json.unlink()
            host_args = ["--shm", args.shm, "--seconds", str(args.seconds + 10),
                         "--period-us", str(spec.host_period_us)]
            load_before = os.getloadavg()
            host = subprocess.Popen([sys.executable, str(HOST_TOOL), *host_args, "--json", str(host_json)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            time.sleep(1.5)  # the host writes the bridge header first
            if host.poll() is not None:
                runs[spec.name] = {"error": "the host side exited early", "host_output": host.communicate()[0]}
                continue
            cmd = f"./shm-pingpong -s {args.seconds}{spec.guest_args}"
            print(f"run {spec.name}: guest `{cmd}`, host period {spec.host_period_us} us ...", flush=True)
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
            checks, metrics = evaluate(guest, host_summary, spec.limits)
            runs[spec.name] = {
                "role": spec.role,
                "decides": spec.decides,
                "guest_command": cmd,
                "host_command": f"shm_pingpong.py --seconds {args.seconds + 10} --period-us {spec.host_period_us}",
                "limits": spec.limits,
                "guest_exit": status,
                "guest_wall_s": guest_wall_s,
                "host_loadavg_1m_before_after": [round(load_before[0], 2), round(os.getloadavg()[0], 2)],
                "guest_output": out,
                "guest_summary": guest,
                "host_summary": host_summary,
                "metrics": metrics,
                # In data-driven mode the guest polls faster than the frames, so the rule does not apply.
                "phase_slip": phase_slip(guest) if guest and "skip_cycles" in guest and not guest.get("poll_us") else None,
                "checks": checks,
                "pass": all(checks.values()),
            }
            print(f"run {spec.name}: " + ", ".join(f"{k}={'PASS' if v else 'FAIL'}" for k, v in checks.items()),
                  flush=True)
    except (RuntimeError, IndexError, KeyError) as err:  # keep the evidence gathered so far
        aborted = repr(err)
    finally:
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / f"{stem}-serial.txt").write_text(console.text(), encoding="utf-8")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    slip_run = profile["slip_run"]
    result: dict[str, Any] = {
        "label": args.label,
        "profile": args.profile,
        "code_commit": commit,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": uname,
        "qnx_clock": clock,
        "threshold_note": profile["threshold_note"],
        "guest_seconds_per_run": args.seconds,
        "timing_note": "QEMU/KVM nested in WSL2; one boot, one run each, comparisons only; echo latency includes both polling periods",
        "phase_slip_verdict_from": slip_run,
        "phase_slip_verdict": ((runs.get(slip_run, {}).get("phase_slip") or {}).get("verdict")) if slip_run else None,
        "runs": runs,
        "aborted": aborted,
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    deciding = [s.name for s in run_specs if s.decides]
    result["pass"] = aborted is None and all(runs.get(name, {}).get("pass") for name in deciding)
    text = json.dumps(result, indent=2)
    for private in (str(REPO), str(Path.home())):  # keep local paths and the user name out of results
        text = text.replace(private, "<repo>" if private == str(REPO) else "~")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    for name, r in runs.items():
        print(name, "PASS" if r.get("pass") else "FAIL", json.dumps(r.get("metrics", {})))
        if r.get("phase_slip"):
            print(name, "phase-slip", json.dumps(r["phase_slip"]))
    print("deciding run(s):", ", ".join(deciding), "->", "PASS" if result["pass"] else "FAIL")
    if slip_run:
        print("phase-slip verdict (from", slip_run + "):", result["phase_slip_verdict"])
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
