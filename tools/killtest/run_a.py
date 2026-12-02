#!/usr/bin/env python3
"""Kill test (a), scripted: watchdog bite -> QMP WATCHDOG -> VM reset -> boot cause 0x1200.

Follows docs/gates/2026-11-28.md section (a). Boots the image through scripts/run-qemu.sh, listens on
QMP, drives the guest's serial console and runs `wdt-bite` (from /system/bin):

  1. `-s`                      boot cause NORMAL (0x0000), watchdog disabled
  2. `-t 500000 -T 500000 -k 100 -d 5`   arm 0.5 s + 0.5 s, kick every 100 ms for 5 s, disarm: no WATCHDOG event
  3. `-t 500000 -T 500000`     arm and never kick: QMP WATCHDOG (reset), then RESET, and the guest reboots
  4. `-s` after the reboot     boot cause WATCHDOG (0x1200)
  5. `-c`, then `-s`           boot cause NORMAL

It writes one JSON file with the versions, the outputs and the timings (CLAUDE.md section 5, item 6).
Timings are host monotonic clock readings, "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks.
Build first: `make -C tools/killtest`, then `./tether build` (it adds `wdt-bite` to the image).
Exit code 0 only if every check passes.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "envcheck"))
sys.path.insert(0, str(REPO / "host" / "qmp"))
from qnx_boot_check import Console  # noqa: E402
from qmp_watch import QmpClient, connect  # noqa: E402

ARMED = b'"event":"armed"'
STARTUP = b"Startup complete"


class TimedConsole(Console):
    """Console that remembers when each chunk of serial output arrived (host monotonic ns)."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.stamps: list[tuple[int, int]] = []  # (buffer length after the chunk, time)
        super().__init__(proc)

    def _read(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = os.read(self.proc.stdout.fileno(), 4096)
            if not chunk:
                return
            now = time.monotonic_ns()
            with self.lock:
                self.buf.extend(chunk)
                self.stamps.append((len(self.buf), now))

    def raw(self) -> bytes:
        with self.lock:
            return bytes(self.buf)

    def time_of(self, offset: int) -> int:
        with self.lock:
            for end, t_ns in self.stamps:
                if end > offset:
                    return t_ns
        raise IndexError(offset)


def json_events(text: str) -> list[dict[str, Any]]:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def find_event(text: str, name: str) -> dict[str, Any] | None:
    found = [e for e in json_events(text) if e.get("event") == name]
    return found[-1] if found else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-killtest-a.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-killtest-a")
    ap.add_argument("--json", default=str(REPO / "results" / "killtest-a.json"))
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="serial transcript and QMP log (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)

    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    runner = str(REPO / "scripts" / "run-qemu.sh")
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    proc = subprocess.Popen([runner], cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0)
    console = TimedConsole(proc)

    events: list[dict[str, Any]] = []  # QMP events with host monotonic times
    qmp_state: dict[str, Any] = {"connected": False, "error": None}  # an empty event list must not hide a dead watcher

    def watch_qmp() -> None:
        sock = None
        for _ in range(100):
            try:
                sock = connect(f"unix:{args.qmp}", 5.0)
                break
            except OSError:
                time.sleep(0.1)
        if sock is None:
            qmp_state["error"] = "could not connect to the QMP socket"
            return
        client = QmpClient(sock)
        try:
            client.handshake()
        except (ConnectionError, OSError, ValueError, RuntimeError) as err:
            qmp_state["error"] = f"handshake failed: {err!r}"
            return
        qmp_state["connected"] = True
        while True:
            try:
                msg = client.read_message(None)
            except (ConnectionError, OSError, ValueError):
                return
            if msg and "event" in msg:
                events.append({"t_ns": time.monotonic_ns(), "event": msg["event"], "data": msg.get("data", {})})

    threading.Thread(target=watch_qmp, daemon=True).start()

    def events_since(t_ns: int, name: str) -> list[dict[str, Any]]:
        return [e for e in events if e["event"] == name and e["t_ns"] >= t_ns]

    def wait_event(name: str, t_ns: int, timeout: float) -> dict[str, Any] | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            found = events_since(t_ns, name)
            if found:
                return found[0]
            time.sleep(0.02)
        return None

    steps: dict[str, Any] = {}
    checks: dict[str, bool] = {}
    timing: dict[str, Any] = {}
    uname = ""
    try:
        up1 = console.wait_for(r"Startup complete", 0, args.boot_timeout) is not None
        checks["guest_boot_1"] = up1
        if not up1:
            raise RuntimeError("the guest did not finish its start-up")
        checks["qmp_watcher_connected"] = bool(qmp_state["connected"])
        console.send("\n")
        time.sleep(1.0)
        uname = console.run("uname -a")[0]
        console.run("cd /system/bin")

        # 1. status before anything
        out, status = console.run("./wdt-bite -s")
        s1 = find_event(out, "status") or {}
        steps["1_status"] = {"output": out, "exit": status}
        checks["step1_boot_cause_normal_disabled"] = (
            s1.get("boot_cause") == "NORMAL" and s1.get("reload_raw") == "0x0000" and s1.get("enabled") == 0)

        # 2. control run: kicks hold the bite off
        t2 = time.monotonic_ns()
        out, status = console.run("./wdt-bite -t 500000 -T 500000 -k 100 -d 5", timeout=40)
        time.sleep(2.5)  # a disarm that did not work would bite within about 1 s
        steps["2_control_kicking"] = {"output": out, "exit": status}
        disarmed = find_event(out, "disarmed") or {}
        checks["step2_disarmed_rc0_kicks_counted"] = disarmed.get("rc") == 0 and disarmed.get("kicks", 0) > 20
        # No WATCHDOG event during the run plus the 2.5 s after the disarm (bite time is about 1 s)
        # is the proof that kicks held the bite off AND that the disarm worked. The status below
        # is kept as evidence only: QEMU does not store what its CONFIG/LOCK handlers accept, so
        # config/lock/enabled read back as the reset values whatever was armed (ENV-06).
        checks["step2_no_watchdog_event"] = not events_since(t2, "WATCHDOG")
        out, status = console.run("./wdt-bite -s")
        steps["2_status_after_control"] = {"output": out, "exit": status}

        # 3. bite: arm and never kick
        mark = console.size()
        t3 = time.monotonic_ns()
        console.send("./wdt-bite -t 500000 -T 500000\n")
        wd = wait_event("WATCHDOG", t3, 30.0)
        rst = wait_event("RESET", t3, 15.0) if wd else None
        up2_match = console.wait_for(r"Startup complete", mark, args.boot_timeout) if rst else None
        up2 = up2_match is not None
        armed_at = console.raw().rfind(ARMED)
        t_armed = console.time_of(armed_at) if armed_at >= mark else None
        steps["3_bite_serial_before_reset"] = {"output": console.text(mark).split("SeaBIOS")[0].strip()}
        checks["step3_qmp_watchdog_event_action_reset"] = bool(wd) and wd["data"].get("action") == "reset"
        checks["step3_qmp_reset_event_after_watchdog"] = bool(rst) and bool(wd) and rst["t_ns"] >= wd["t_ns"]
        checks["step3_guest_rebooted_and_started"] = up2
        if wd and t_armed:
            timing["armed_line_to_qmp_watchdog_ms"] = round((wd["t_ns"] - t_armed) / 1e6, 1)
        if wd and rst:
            timing["qmp_watchdog_to_qmp_reset_ms"] = round((rst["t_ns"] - wd["t_ns"]) / 1e6, 1)
        if rst and up2:
            raw = console.raw()
            second = raw.find(STARTUP, mark)
            timing["qmp_reset_to_guest_startup_complete_s"] = round((console.time_of(second) - rst["t_ns"]) / 1e9, 1)
        if not up2:
            raise RuntimeError("no WATCHDOG/RESET/reboot sequence")

        # 4. boot cause after the reboot
        mark4 = console.size()
        console.send("\n")
        time.sleep(1.0)
        console.run("cd /system/bin")
        out, status = console.run("./wdt-bite -s")
        s4 = find_event(out, "status") or {}
        steps["4_status_after_reboot"] = {"output": out, "exit": status}
        checks["step4_boot_cause_watchdog_0x1200"] = s4.get("boot_cause") == "WATCHDOG" and s4.get("reload_raw") == "0x1200"

        # 5. clear, then status
        out, status = console.run("./wdt-bite -c")
        steps["5_clear"] = {"output": out, "exit": status}
        out, status = console.run("./wdt-bite -s")
        s5 = find_event(out, "status") or {}
        steps["5_status_after_clear"] = {"output": out, "exit": status}
        checks["step5_boot_cause_normal_after_clear"] = s5.get("boot_cause") == "NORMAL" and s5.get("reload_raw") == "0x0000"
    except (RuntimeError, IndexError, KeyError) as err:  # keep the evidence gathered so far
        steps["aborted"] = repr(err)
    finally:
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        raw_dir = Path(args.raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / "killtest-a-serial.txt").write_text(console.text(), encoding="utf-8")
        t0 = events[0]["t_ns"] if events else 0
        with (raw_dir / "killtest-a-qmp.jsonl").open("w", encoding="utf-8") as log:
            for e in events:
                log.write(json.dumps({"t_ms_since_first_event": round((e["t_ns"] - t0) / 1e6, 1), "src": "qmp",
                                      "event": e["event"], "data": e["data"]}) + "\n")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": uname,
        "watchdog_arming": "stage 1 = 500000 us, stage 2 = 500000 us (bite about 1 s after the last kick)",
        "timing_note": "host monotonic clock; QEMU/KVM nested in WSL2; one run each, comparisons only",
        "timing": timing,
        "qmp_events": [{"event": e["event"], "data": e["data"]} for e in events],
        "qmp_watcher": dict(qmp_state),
        "checks": checks,
        "steps": steps,
        "host": {"kernel": platform.release(), "python": platform.python_version()},
    }
    result["pass"] = bool(checks) and all(checks.values()) and "aborted" not in steps
    text = json.dumps(result, indent=2)
    for private in (str(REPO), str(Path.home())):  # keep local paths and the user name out of results
        text = text.replace(private, "<repo>" if private == str(REPO) else "~")
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + name)
    print("timing:", timing)
    print("qmp events:", [e["event"] for e in events])
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
