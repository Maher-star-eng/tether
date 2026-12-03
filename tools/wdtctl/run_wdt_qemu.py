#!/usr/bin/env python3
"""First run of the wdt-i6300esb driver (/dev/wdt0) in QEMU, scripted.

Boots the image through scripts/run-qemu.sh, listens on QMP, drives the guest's serial console and runs
`wdt-i6300esb` and `wdtctl` from /system/bin. Steps, in this order, with the pass rule of each:

  1   `wdt-i6300esb -v &` as root: a "start" line (uid 0, mode 0600), boot cause NORMAL, /dev/wdt0 exists
  2   `wdtctl status`: armed 0, timing_set 0
  3   `wdtctl enable` before any timeout: EINVAL
  4   `wdtctl set 0 1`: EINVAL; `set 500000 500000`: both stages >= 500000000 ns at the 1 MHz scale
  5   `wdtctl run -k 100 -d 5`: 40 to 51 kicks, exit 0, no QMP WATCHDOG or RESET in the run or 2.5 s after
  6   `wdtctl open-test` as qnxuser (1000:1000) fails with EACCES or EPERM; as root it succeeds
  11  slog2info has start, boot_cause, set_timeout and enable lines of the driver (captured here, because
      the log buffers do not survive the reset of step 7)
  7   `wdtctl set 500000 500000; wdtctl bite`: QMP WATCHDOG (action reset) 800 to 1300 ms after the
      "armed" line, then RESET, and the guest boots again
  8   after the reboot the driver reports boot cause WATCHDOG, raw 0x1200, and so does `wdtctl boot-cause`
  9   `slay wdt-i6300esb`: the process and /dev/wdt0 go away; a new start reports boot cause NORMAL
  10  `set`, `enable`, then `slay` at once: the driver is gone and QMP WATCHDOG (action reset) still comes
      800 to 1300 ms after the "enable" line

A failed step is recorded and the run goes on with the steps that do not depend on it; a dependent step is
recorded as "not run". It writes one JSON file with the versions, outputs and timings (CLAUDE.md section 5,
item 6); the serial transcript and the QMP log go to results/raw/. Timings are host monotonic clock
readings, "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks. Nothing here sets the LOCK bit.

Build first: `make -C drivers/wdt-i6300esb && make -C tools/wdtctl`, then `./tether build`.
Exit code 0 only if every step passes (step 11 is optional and does not count).

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "envcheck"))
sys.path.insert(0, str(REPO / "tools" / "killtest"))
sys.path.insert(0, str(REPO / "host" / "qmp"))
from qmp_watch import QmpClient, connect  # noqa: E402
from run_a import TimedConsole  # noqa: E402

BITE_WINDOW_MS = (800.0, 1300.0)  # nominal: stage 1 + stage 2 = 1000.0013 ms
KICKS_RANGE = (40, 51)            # 5 s with one kick per 100 ms of guest time
NONROOT = "1000:1000"             # qnxuser in the mkqnximage image
EVENT_RX = re.compile(r'\{"t_mono_ns":\d+,[^{}\n]*\}')  # flat JSON lines, possibly after a shell prompt
DRIVER = "wdt-i6300esb"


def events_in(text: str, src: str, name: str) -> list[dict[str, Any]]:
    found = []
    for m in EVENT_RX.finditer(text):
        try:
            ev = json.loads(m.group(0))
        except ValueError:
            continue
        if ev.get("src") == src and ev.get("event") == name:
            found.append(ev)
    return found


def last_event(text: str, src: str, name: str) -> dict[str, Any]:
    found = events_in(text, src, name)
    return found[-1] if found else {}


def key_lines(text: str, *needles: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if any(n in ln for n in needles)]


def driver_process_lines(text: str) -> list[str]:
    """Lines of `pidin arg` output that list the driver (not its own JSON or the typed command)."""
    rx = re.compile(r"^\s*\d+\s+\S*" + re.escape(DRIVER) + r"(\s|$)")
    return [ln.strip() for ln in text.splitlines() if rx.search(ln)]


class Qmp:
    """QMP events with their host monotonic arrival time."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.events: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {"connected": False, "error": None}  # no events must not mean a dead watcher
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        sock = None
        for _ in range(100):
            try:
                sock = connect(f"unix:{self.path}", 5.0)
                break
            except OSError:
                time.sleep(0.1)
        if sock is None:
            self.state["error"] = "could not connect to the QMP socket"
            return
        client = QmpClient(sock)
        try:
            client.handshake()
        except (ConnectionError, OSError, ValueError, RuntimeError) as err:
            self.state["error"] = f"handshake failed: {err!r}"
            return
        self.state["connected"] = True
        while True:
            try:
                msg = client.read_message(None)
            except (ConnectionError, OSError, ValueError):
                return
            if msg and "event" in msg:
                self.events.append({"t_ns": time.monotonic_ns(), "event": msg["event"], "data": msg.get("data", {}),
                                    "qemu_ts": msg.get("timestamp")})

    def since(self, t_ns: int, *names: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] in names and e["t_ns"] >= t_ns]

    def wait(self, name: str, t_ns: int, timeout: float) -> dict[str, Any] | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            found = self.since(t_ns, name)
            if found:
                return found[0]
            time.sleep(0.02)
        return None


class Run:
    def __init__(self, console: TimedConsole, qmp: Qmp, boot_timeout: float) -> None:
        self.console = console
        self.qmp = qmp
        self.boot_timeout = boot_timeout
        self.steps: dict[str, dict[str, Any]] = {}
        self.timing: dict[str, Any] = {}

    # ---- bookkeeping ----
    def record(self, step: str, title: str, checks: dict[str, bool], keys: list[str], outputs: dict[str, str],
               **extra: Any) -> bool:
        ok = bool(checks) and all(checks.values())
        self.steps[step] = {"title": title, "result": "pass" if ok else "fail", "checks": checks,
                            "key_lines": keys, **extra, "outputs": outputs}
        print(f"step {step:>2} {'PASS' if ok else 'FAIL'}  {title}", flush=True)
        for name, good in checks.items():
            if not good:
                print(f"           failed check: {name}", flush=True)
        return ok

    def skip(self, step: str, title: str, why: str) -> None:
        self.steps[step] = {"title": title, "result": "not run", "why": why}
        print(f"step {step:>2} NOT RUN  {title}: {why}", flush=True)

    # ---- guest helpers ----
    def sh(self, command: str, timeout: float = 60.0) -> tuple[str, str]:
        return self.console.run(command, timeout)

    def shell_ready(self) -> None:
        self.console.send("\n")
        time.sleep(1.0)
        self.sh("cd /system/bin")

    def start_driver(self) -> str:
        """Start the driver in the background; return the console output up to its boot_cause line."""
        mark = self.console.size()
        self.sh(f"./{DRIVER} -v &")
        self.console.wait_for(r'"src":"' + DRIVER + r'","event":"boot_cause"[^\n]*\}', mark, 15.0)
        return self.console.text(mark)

    def time_of_line(self, needle: bytes, mark: int) -> int | None:
        at = self.console.raw().find(needle, mark)
        return self.console.time_of(at) if at >= 0 else None

    def wait_reboot(self, mark: int, t_cmd: int) -> dict[str, Any]:
        """Wait for QMP WATCHDOG, then RESET, then the guest's next start-up."""
        wd = self.qmp.wait("WATCHDOG", t_cmd, 30.0)
        rst = self.qmp.wait("RESET", t_cmd, 15.0) if wd else None
        up = bool(rst) and self.console.wait_for(r"Startup complete", mark, self.boot_timeout) is not None
        before_reset = self.console.text(mark).split("SeaBIOS")[0].strip()
        return {"watchdog": wd, "reset": rst, "up": up, "before_reset": before_reset}

    def bite_timing(self, key: str, needle: bytes, mark: int, seen: dict[str, Any]) -> float | None:
        wd, rst = seen["watchdog"], seen["reset"]
        t_line = self.time_of_line(needle, mark)
        ms = round((wd["t_ns"] - t_line) / 1e6, 1) if wd and t_line else None
        entry: dict[str, Any] = {"enable_line_to_qmp_watchdog_ms": ms}
        if wd and rst:
            entry["qmp_watchdog_to_qmp_reset_ms"] = round((rst["t_ns"] - wd["t_ns"]) / 1e6, 1)
        if rst and seen["up"]:
            at = self.console.raw().find(b"Startup complete", mark)
            entry["qmp_reset_to_guest_startup_complete_s"] = round((self.console.time_of(at) - rst["t_ns"]) / 1e9, 1)
        self.timing[key] = entry
        return ms


def run_steps(r: Run) -> dict[str, str]:
    c = r.console
    guest: dict[str, str] = {}
    if c.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
        raise RuntimeError("the guest did not finish its start-up")
    c.send("\n")
    time.sleep(1.0)
    guest["uname"] = r.sh("uname -a")[0]
    guest["id_root"] = r.sh("id")[0]
    r.sh("cd /system/bin")

    # 1. start
    out = r.start_driver()
    ls, ls_rc = r.sh("ls -l /dev/wdt0")
    procs = r.sh("pidin arg")[0]
    start, boot = last_event(out, DRIVER, "start"), last_event(out, DRIVER, "boot_cause")
    started = r.record("1", "driver start", {
        "start_line_uid0_mode0600": start.get("uid") == 0 and start.get("mode") == "0600",
        "boot_cause_NORMAL": boot.get("boot_cause") == "NORMAL",
        "dev_wdt0_exists": ls_rc == "0" and "/dev/wdt0" in ls,
    }, key_lines(out, '"event":"start"', '"event":"boot_cause"') + key_lines(ls, "/dev/wdt0"),
        {"start": out, "ls": ls, "driver_processes": "\n".join(driver_process_lines(procs))})
    if not started and not (ls_rc == "0"):
        for n, title in STEP_TITLES.items():
            if n != "1":
                r.skip(n, title, "the driver did not start")
        return guest

    # 2. status
    out, rc = r.sh("./wdtctl status")
    st = last_event(out, "wdtctl", "status")
    r.record("2", STEP_TITLES["2"], {
        "armed_0": st.get("armed") == 0, "timing_set_0": st.get("timing_set") == 0,
    }, key_lines(out, '"event":"status"'), {"status": out}, exit_status=rc)

    # 3. enable before a timeout
    out, rc = r.sh("./wdtctl enable")
    err = last_event(out, "wdtctl", "error")
    r.record("3", STEP_TITLES["3"], {
        "EINVAL": err.get("op") == "enable" and err.get("errno_name") == "EINVAL" and rc != "0",
    }, key_lines(out, '"src":"wdtctl"'), {"enable": out}, exit_status=rc)

    # 4. timeouts
    out_bad, rc_bad = r.sh("./wdtctl set 0 1")
    out_ok, rc_ok = r.sh("./wdtctl set 500000 500000")
    err = last_event(out_bad, "wdtctl", "error")
    to = last_event(out_ok, "wdtctl", "set_timeout")
    r.record("4", STEP_TITLES["4"], {
        "set_0_1_EINVAL": err.get("errno_name") == "EINVAL" and rc_bad != "0",
        "set_500000_accepted_1MHz": rc_ok == "0" and to.get("scale") == "1MHz",
        "stages_at_least_500000000_ns": to.get("stage1_ns", 0) >= 500000000 and to.get("stage2_ns", 0) >= 500000000,
    }, key_lines(out_bad, '"src":"wdtctl"') + key_lines(out_ok, '"src":"wdtctl"'),
        {"set_0_1": out_bad, "set_500000": out_ok})

    # 5. kicks hold the bite off
    mark = c.size()
    t5 = time.monotonic_ns()
    out, rc = r.sh("./wdtctl run -k 100 -d 5", timeout=40)
    host_s = round((time.monotonic_ns() - t5) / 1e9, 2)
    time.sleep(2.5)  # a disarm that did not work would bite within about 1 s
    seen = r.qmp.since(t5, "WATCHDOG", "RESET")
    full = c.text(mark)
    done = last_event(full, "wdtctl", "disarmed")
    r.record("5", STEP_TITLES["5"], {
        "exit_0": rc == "0",
        "kicks_40_to_51": KICKS_RANGE[0] <= done.get("kicks", 0) <= KICKS_RANGE[1],
        "driver_logged_enable_and_disable": bool(events_in(full, DRIVER, "enable")) and
                                            bool(events_in(full, DRIVER, "disable")),
        "no_qmp_watchdog_or_reset": not seen,
    }, key_lines(full, '"event":"disarmed"', '"event":"enable"', '"event":"disable"'), {"run": full},
        kicks=done.get("kicks"), host_seconds_for_the_run=host_s, qmp_events_seen=[e["event"] for e in seen])

    # 6. permissions
    who, _ = r.sh(f"on -u {NONROOT} id")
    out_user, rc_user = r.sh(f"on -u {NONROOT} /system/bin/wdtctl open-test")
    out_root, rc_root = r.sh("./wdtctl open-test")
    nu = last_event(out_user, "wdtctl", "open")
    rt = last_event(out_root, "wdtctl", "open")
    r.record("6", STEP_TITLES["6"], {
        "command_ran_as_uid_1000": "uid=1000" in who,
        "nonroot_open_refused_EACCES_or_EPERM": nu.get("ok") == 0 and nu.get("errno_name") in ("EACCES", "EPERM"),
        "root_open_ok": rt.get("ok") == 1 and rc_root == "0",
    }, key_lines(who, "uid=") + key_lines(out_user, '"event":"open"') + key_lines(out_root, '"event":"open"'),
        {"id_as_user": who, "open_as_user": out_user, "open_as_root": out_root},
        nonroot_errno=nu.get("errno_name"), nonroot_errno_value=nu.get("errno"), nonroot_exit_status=rc_user)

    # 11. slog2info, before the reset wipes it
    slog, rc = r.sh("slog2info", timeout=90)
    mine = [ln.strip() for ln in slog.splitlines() if "wdt" in ln.lower()]
    r.record("11", STEP_TITLES["11"], {
        name: any(needle in ln for ln in mine)
        for name, needle in (("start_line", "start path="), ("boot_cause_line", "boot_cause="),
                             ("set_timeout_line", "set_timeout req="), ("enable_line", "enable stage1="))
    }, mine[:4], {"slog2info_wdt_lines": "\n".join(mine[:40])}, wdt_line_count=len(mine))

    # 7. bite through the driver
    mark = c.size()
    t7 = time.monotonic_ns()
    c.send("./wdtctl set 500000 500000; ./wdtctl bite\n")
    seen7 = r.wait_reboot(mark, t7)
    ms = r.bite_timing("step7_bite", b'"src":"wdtctl","event":"armed"', mark, seen7)
    waits = events_in(seen7["before_reset"], "wdtctl", "waiting")
    wd, rst = seen7["watchdog"], seen7["reset"]
    r.record("7", STEP_TITLES["7"], {
        "qmp_watchdog_action_reset": bool(wd) and wd["data"].get("action") == "reset",
        "qmp_reset_after_watchdog": bool(wd) and bool(rst) and rst["t_ns"] >= wd["t_ns"],
        "watchdog_800_to_1300_ms_after_armed": ms is not None and BITE_WINDOW_MS[0] <= ms <= BITE_WINDOW_MS[1],
        "guest_booted_again": seen7["up"],
    }, key_lines(seen7["before_reset"], '"event":"armed"') +
        ([f"last waiting line: elapsed_ms {waits[-1].get('elapsed_ms')} (guest clock)"] if waits else []),
        {"serial_before_reset": seen7["before_reset"]}, enable_line_to_qmp_watchdog_ms=ms,
        last_waiting_elapsed_ms_guest=waits[-1].get("elapsed_ms") if waits else None)

    # 8. boot cause after the reboot
    if seen7["up"]:
        r.shell_ready()
        out = r.start_driver()
        out_bc, _ = r.sh("./wdtctl boot-cause")
        boot = last_event(out, DRIVER, "boot_cause")
        bc = last_event(out_bc, "wdtctl", "boot_cause")
        r.record("8", STEP_TITLES["8"], {
            "driver_boot_cause_WATCHDOG_0x1200": boot.get("boot_cause") == "WATCHDOG" and boot.get("boot_raw") == "0x1200",
            "wdtctl_boot_cause_WATCHDOG": bc.get("boot_cause") == "WATCHDOG",
        }, key_lines(out, '"event":"boot_cause"') + key_lines(out_bc, '"src":"wdtctl"'),
            {"start": out, "boot_cause": out_bc})
    else:
        r.skip("8", STEP_TITLES["8"], "step 7 did not reset and reboot the guest")
        c.send("\x03")  # stop a `wdtctl bite` that is still waiting, then disarm and carry on
        time.sleep(1.0)
        r.shell_ready()
        r.sh("./wdtctl disable")

    # 9. flag cleared at start
    before = driver_process_lines(r.sh("pidin arg")[0])
    out_slay, rc_slay = r.sh(f"slay {DRIVER}")
    time.sleep(1.0)
    after = driver_process_lines(r.sh("pidin arg")[0])
    ls, ls_rc = r.sh("ls -l /dev/wdt0")
    gone = bool(before) and not after and ls_rc != "0"
    checks = {"one_instance_before": len(before) == 1, "slay_removed_process_and_dev_wdt0": gone}
    outputs = {"processes_before": "\n".join(before), "slay": out_slay, "processes_after": "\n".join(after),
               "ls_after_slay": ls}
    restarted = False
    if gone:
        out = r.start_driver()
        boot = last_event(out, DRIVER, "boot_cause")
        checks["new_instance_boot_cause_NORMAL"] = boot.get("boot_cause") == "NORMAL"
        restarted = bool(boot)
        outputs["restart"] = out
        keys = key_lines(ls, "wdt0") + key_lines(out, '"event":"boot_cause"')
    else:
        keys = before + after + key_lines(ls, "wdt0")
    r.record("9", STEP_TITLES["9"], checks, keys, outputs, slay_exit_status=rc_slay)

    # 10. driver death does not disarm
    if not restarted:
        r.skip("10", STEP_TITLES["10"], "no freshly started driver after step 9")
        return guest
    mark = c.size()
    t10 = time.monotonic_ns()
    c.send(f"./wdtctl set 500000 500000 && ./wdtctl enable && slay {DRIVER}; "
           "sleep 0.3; ls -l /dev/wdt0; pidin arg; echo CHECK-AFTER-SLAY-DONE\n")
    seen10 = r.wait_reboot(mark, t10)
    ms = r.bite_timing("step10_bite_after_slay", b'"src":"wdtctl","event":"enable"', mark, seen10)
    before_reset = seen10["before_reset"]
    enable_at = before_reset.find('"src":"wdtctl","event":"enable"')
    done_at = re.search(r"(?m)^CHECK-AFTER-SLAY-DONE\s*$", before_reset)
    segment = before_reset[enable_at:done_at.start()] if enable_at >= 0 and done_at else ""
    wd, rst = seen10["watchdog"], seen10["reset"]
    r.record("10", STEP_TITLES["10"], {
        "check_after_slay_finished_before_reset": bool(segment),
        "driver_gone_before_the_bite": bool(segment) and not driver_process_lines(segment)
                                       and bool(re.search(r"wdt0.*No such file", segment)),
        "qmp_watchdog_action_reset": bool(wd) and wd["data"].get("action") == "reset",
        "watchdog_800_to_1300_ms_after_enable": ms is not None and BITE_WINDOW_MS[0] <= ms <= BITE_WINDOW_MS[1],
        "qmp_reset_after_watchdog": bool(wd) and bool(rst) and rst["t_ns"] >= wd["t_ns"],
        "guest_booted_again": seen10["up"],
    }, key_lines(before_reset, '"src":"wdtctl","event":"enable"', "No such file", "CHECK-AFTER-SLAY-DONE")[-3:],
        {"serial_before_reset": before_reset}, enable_line_to_qmp_watchdog_ms=ms)

    # extra evidence, not a pass rule: what a new driver reports after that second bite
    if seen10["up"]:
        r.shell_ready()
        out = r.start_driver()
        r.steps["10"]["extra_boot_cause_after_second_bite"] = key_lines(out, '"event":"boot_cause"')
    return guest


STEP_TITLES = {
    "1": "driver start", "2": "status before anything", "3": "enable before a timeout",
    "4": "timeouts", "5": "kicks hold the bite off", "6": "permissions", "11": "slog2info lines",
    "7": "bite through the driver", "8": "boot cause after the reboot", "9": "flag cleared at start",
    "10": "driver death does not disarm",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "missing"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-wdt.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-wdt")
    ap.add_argument("--json", default=str(REPO / "results" / "wdt-qemu.json"))
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="serial transcript and QMP log (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    out_path = Path(args.json)
    if out_path.exists():
        print(f"{out_path.name} exists already; move it away or pass --json (a recorded run is not overwritten)")
        return 2

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)

    def git(*cmd: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *cmd], capture_output=True, text=True).stdout.strip()

    code = {"commit": git("rev-parse", "--short", "HEAD"),
            "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "drivers", "include", "tools", "scripts"),
            "sha256_" + DRIVER: sha256(REPO / "drivers" / DRIVER / DRIVER),
            "sha256_wdtctl": sha256(REPO / "tools" / "wdtctl" / "wdtctl")}
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = TimedConsole(proc)
    qmp = Qmp(args.qmp)
    r = Run(console, qmp, args.boot_timeout)

    guest: dict[str, str] = {}
    aborted = None
    try:
        guest = run_steps(r)
    except (RuntimeError, IndexError, KeyError, OSError) as err:  # keep the evidence gathered so far
        aborted = repr(err)
        print("aborted:", aborted)
    finally:
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        raw_dir = Path(args.raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / "wdt-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
        t0 = qmp.events[0]["t_ns"] if qmp.events else 0
        with (raw_dir / "wdt-qemu-qmp.jsonl").open("w", encoding="utf-8") as log:
            for e in qmp.events:
                log.write(json.dumps({"t_ms_since_first_event": round((e["t_ns"] - t0) / 1e6, 1), "src": "qmp",
                                      "event": e["event"], "data": e["data"], "qemu_ts": e["qemu_ts"]}) + "\n")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    order = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11"]
    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": guest.get("uname", ""),
        "code": code,
        "watchdog_arming": "stage 1 = 500000 us, stage 2 = 500000 us, 1 MHz scale (bite about 1 s after enable or the last kick)",
        "pass_rules": {"bite_window_ms": list(BITE_WINDOW_MS), "kicks_in_5_s_run": list(KICKS_RANGE),
                       "nonroot_user": NONROOT, "step_texts": "module docstring of tools/wdtctl/run_wdt_qemu.py"},
        "timing_note": "host monotonic clock, from the arrival of the serial line to the arrival of the QMP event; "
                       "QEMU/KVM nested in WSL2; one run, comparisons only",
        "timing": r.timing,
        "summary": {n: r.steps.get(n, {}).get("result", "not run") for n in order},
        "qmp_events": [{"event": e["event"], "data": e["data"]} for e in qmp.events],
        "qmp_watcher": dict(qmp.state),
        "steps": {n: r.steps[n] for n in order if n in r.steps},
        "aborted": aborted,
        "host": {"kernel": platform.release(), "python": platform.python_version()},
    }
    result["pass"] = (aborted is None and bool(qmp.state["connected"])
                      and all(v == "pass" for n, v in result["summary"].items() if n != "11"))
    text = json.dumps(result, indent=2)
    for private, public in ((str(REPO), "<repo>"), (str(Path.home()), "~")):  # no local paths or user name
        text = text.replace(private, public)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    print("summary:", result["summary"])
    print("timing:", r.timing)
    print("qmp events:", [e["event"] for e in qmp.events])
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path.name)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
