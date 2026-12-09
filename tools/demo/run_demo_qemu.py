#!/usr/bin/env python3
"""The scripted demo (docs/decisions.md DEMO-01) on QNX in QEMU, one run: fly, crash, hang, stall, bite, safe descent,
reboot, resume. The end-to-end gate is three of these in a row, each passing every step.

One run is one boot sequence: boot 1 = steps 1 to 5 (the stall of step 4 ends in the bite), boot 2 = steps 6 and 7.
It reuses the KH-01 runner's plumbing (apps/kicker/test/run_kh_qemu.py: console, `Kh`, `KhSim`, the fault follower and
the result writer), so the guest set-up is the same: same image, users and start-up as KH-01 step 1, every option at its
default (kicker grace 286 ms, `flightctl -H`, ESC staleness 300 ms, kicker started without -b). The host simulator
(`sim_bridge.py --publish-every 2 --pace realtime --qmp ...`, trajectory every 20 ms, per-step trace) runs for the whole
run and is the only QMP client; every QMP event (WATCHDOG, RESET) is read from its log with its host arrival time.

The stall of step 4 is injected INSIDE QNX (`seu-inject stall -d 3000`, as root, STALL-01): never QMP `stop`, never
SIGSTOP. Nothing here sets the watchdog LOCK bit.

Pass rules: the table in docs/decisions.md DEMO-01, copied as checks (the names say which clause each one is). They are
fixed before the runs and are not changed by this script. Where the table leaves a measure open, this is how it is
measured (fixed before the counted runs):
  - Step 1 "10 s of hover": the window starts at the ESC's first GUEST record after START (host read time) and lasts
    10 s. The ESC must not leave GUEST in the window and none of the listed kicker events or a QMP WATCHDOG may occur in
    it. Position and tilt are checked AT THE END of the window, on the trajectory (host clock): the plant starts on the
    ground (z = 0.055 m) and takes about 2.5 s to reach (0, 0, 1), so "within 0.10 m throughout" cannot be meant. How
    long the take-off took is reported.
  - Steps 2 and 3 "ESC back in GUEST within 5 s (host)": step 3 as in KH-01 step 4 (the ESC's return to GUEST, from the
    kicker's SAFE_REQ_CLEARED, both read by the simulator). Step 2: a crash does not take the ESC out of GUEST; the check
    is that the ESC is in GUEST 5 s after the injection (host), which also holds if it went SAFE and came back by then.
  - "10 s later within 0.25 m of (0, 0, 1)": 10 s after the ESC is back in GUEST (host time of that record; for a crash
    that never left GUEST: after the injection), on the trajectory. The next fault is injected 1 s after that instant, so
    faults are at least 11 s apart ("5 s apart" is read as a minimum, because each fault is checked 10 s after it).
  - Step 4 "after the host sends the command": the host time at which the runner writes the command line to the serial
    console. The ESC rule: a SAFE entry with reason qmp_watchdog, or a SAFE_UPGRADED to it (ESC-04: the ESC's own
    staleness puts it in SAFE `esc_cmd_stale` first), at 0 to 300 ms after the QMP event (host).
  - Step 5: the bite is the QMP WATCHDOG event (host read time); LANDED is the ESC's MODE record (host). "unsafe_cmds
    stays 0": every STATS record since the stall command and no UNSAFE_CMD record. Tilt during the descent is the maximum
    on the trajectory from the ESC's first SAFE entry after the command to LANDED. "No hand-back in the air": no ESC
    MODE record to GUEST between the command and LANDED.
  - Step 6: the dashboard's reset banner is host/dashboard/dashboard.py's EventStateTracker fed with the run's complete
    host log, in order; its last_reset must be a BOOT_CAUSE with cause WATCHDOG (it shows kind WATCHDOG, from the QMP
    event, until the guest's own BOOT_CAUSE arrives; both are reported).
  - Step 7: "within 20 s of the re-arm the drone is back within 0.10 m of (0, 0, 1) with tilt < 5 deg": some trajectory
    sample at or after the ESC's re-arm record and within 20 s of it meets both. When it first did is reported.
Clocks (CLOCK-01): every time names its clock: host = the simulator's/runner's monotonic clock; guest = QNX
CLOCK_MONOTONIC stamps; "guest to host via sync" = the tether_sync conversion. They are never mixed in one number.

Reported, no limit: the per-step times, stall -> WATCHDOG, bite -> LANDED, reset -> BOOT_CAUSE, re-arm -> back at
(0, 0, 1), the ESC's >= 2 ms missed_frames, the winning ESC reason in step 3, VM stalls over 100 ms (EVID-02, never
excluded) and the gaps of 5 or more host steps (PAUSE-01).

Timings are "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks.

Build first (make in apps/kicker apps/flightctl apps/seu-inject, the drivers and tools, then `./tether build`).
Run with the Python that has MuJoCo: `.venv/bin/python tools/demo/run_demo_qemu.py` (the next free
results/demo-qemu-N.json, or --json PATH). Exit code 0 only if all 7 steps pass.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "apps" / "kicker" / "test"))
sys.path.insert(0, str(REPO / "host" / "dashboard"))
import dashboard  # noqa: E402  (host/dashboard/dashboard.py: EventStateTracker)
import run_kh_qemu as kh  # noqa: E402

fcq = kh.fcq
Record = dict[str, Any]
evs, first, after, ms, host_ms, guest_ms, synced_ms, secs = (kh.evs, kh.first, kh.after, kh.ms, kh.host_ms, kh.guest_ms,
                                                             kh.synced_ms, kh.secs)

TARGET = (0.0, 0.0, 1.0)
CRASH_ID, HANG_ID, STALL_ID = 101, 102, 103
STALL_DURATION_MS = 3000
HOVER_S = 10.0
HOVER_DIST_M, HOVER_TILT_DEG = 0.10, 5.0
RECOVER_DIST_M = 0.25
AFTER_FAULT_S = 10.0
NEXT_FAULT_AFTER_CHECK_S = 1.0
ESC_GUEST_WITHIN_S = 5.0
BITE_WINDOW_MS = (800.0, 1500.0)
ESC_AFTER_WATCHDOG_MS = 300.0
LANDED_WITHIN_S = 30.0
DESCENT_TILT_MAX_DEG = 20.0
RESUME_WITHIN_S = 20.0
RAW_BOOT_CAUSE_WATCHDOG = 0x1200
TRAJ_MAX_GAP_NS = 100_000_000      # a trajectory sample further than this from the asked time does not count
STEP_TITLES = {
    "1": "fly: start-up and 10 s of hover", "2": "crash -> HAM restart", "3": "hang -> kill -> HAM restart",
    "4": "stall -> bite", "5": "safe descent", "6": "reboot, last reset: WATCHDOG", "7": "resume",
}
ORDER = list(STEP_TITLES)
Deferred = Callable[[dict[str, Any]], tuple[dict[str, bool], Record]]


# ---------------------------------------------------------------------------------------------------------
# Pure helpers and checks (no guest, no simulator), so that they can be tried with made-up records.
# ---------------------------------------------------------------------------------------------------------
def qpos_dist(q: list[float]) -> float:
    return math.dist(q[:3], TARGET)


def qpos_tilt_deg(q: list[float]) -> float:
    """Angle between the body +z axis and world +z, from the quaternion qpos[3:7] = (w, x, y, z) (as host/sim/plant.py)."""
    qw, qx, qy, qz = (float(v) for v in q[3:7])
    norm2 = qw * qw + qx * qx + qy * qy + qz * qz
    if norm2 <= 0.0:
        return 0.0
    cos_tilt = max(-1.0, min(1.0, 1.0 - 2.0 * (qx * qx + qy * qy) / norm2))
    return math.degrees(math.acos(cos_tilt))


def traj_columns(rows: list[Record]) -> dict[str, list[Any]]:
    """The simulator's trajectory records (host clock `t_mono_ns`, qpos, ESC mode) as columns."""
    cols: dict[str, list[Any]] = {"t": [], "dist": [], "tilt": [], "z": [], "mode": []}
    for r in rows:
        q = r["qpos"]
        cols["t"].append(int(r["t_mono_ns"]))
        cols["dist"].append(qpos_dist(q))
        cols["tilt"].append(qpos_tilt_deg(q))
        cols["z"].append(float(q[2]))
        cols["mode"].append(r.get("mode"))
    return cols


def traj_at(tr: dict[str, list[Any]], t_ns: int | None) -> Record | None:
    """The first trajectory sample at or after t_ns (host clock), None if there is none within 100 ms of it."""
    if t_ns is None or not tr.get("t"):
        return None
    i = bisect.bisect_left(tr["t"], t_ns)
    if i >= len(tr["t"]) or tr["t"][i] - t_ns > TRAJ_MAX_GAP_NS:
        return None
    return {"t_host_ns": tr["t"][i], "dist_m": tr["dist"][i], "tilt_deg": tr["tilt"][i], "z_m": tr["z"][i]}


def traj_span(tr: dict[str, list[Any]], lo: int, hi: int) -> range:
    """Indices of the samples with lo <= t <= hi."""
    if not tr.get("t"):
        return range(0)
    return range(bisect.bisect_left(tr["t"], lo), bisect.bisect_right(tr["t"], hi))


def esc_mode_at(records: list[Record], t_ns: int, initial: str = "GUEST") -> str:
    """The ESC's mode at host time t_ns: the `to` of the last MODE record at or before it."""
    mode = initial
    for m in kh.esc_modes(records):
        if m.get("t_mono_ns", 0) <= t_ns:
            mode = str(m.get("to"))
    return mode


def back_in_guest_ns(f: Record) -> int | None:
    """Host time from which '10 s later' counts: the ESC's return to GUEST, or the injection if it never left GUEST."""
    if f.get("esc_safe"):
        return (f.get("esc_back") or {}).get("t_mono_ns")
    return (f.get("rx") or {}).get("t_mono_ns")


def window_between(records: list[Record], lo: int, hi: int) -> list[Record]:
    return [x for x in records if lo <= x.get("t_mono_ns", 0) <= hi]


def check_hover_events(records: list[Record], t_arm: int, t_end: int) -> tuple[dict[str, bool], Record]:
    """Step 1, the events of the 10 s after the ESC reached GUEST (the position and tilt are a trajectory check)."""
    inw = window_between(records, t_arm, t_end)
    left = [m for m in kh.esc_modes(inw) if m.get("to") != "GUEST"]
    bad = [x for x in inw if x.get("src") == "kicker" and x.get("event") in ("HANG", "OVERRUN", "CTL_DIED", "KICKS_WITHHELD")]
    wd = evs(inw, "qmp", "WATCHDOG")
    checks = {
        "ESC_stays_GUEST_for_the_10_s": not left,
        "no_kicker_HANG_OVERRUN_CTL_DIED_KICKS_WITHHELD": not bad,
        "no_QMP_WATCHDOG": not wd,
    }
    return checks, {"unexpected_records": left + bad + wd}


def pose_check(tr: dict[str, list[Any]], t_ns: int | None, dist_max: float, tilt_max: float | None,
               label: str) -> tuple[dict[str, bool], Record]:
    """Position (and tilt) of the trajectory at a host time."""
    p = traj_at(tr, t_ns)
    checks = {f"{label}_position_within_{dist_max:.2f}_m_of_0_0_1": p is not None and p["dist_m"] <= dist_max}
    if tilt_max is not None:
        checks[f"{label}_tilt_below_{tilt_max:g}_deg"] = p is not None and p["tilt_deg"] < tilt_max
    return checks, {f"{label}_pose": p}


def first_within(tr: dict[str, list[Any]], lo: int, hi: int, dist_max: float, tilt_max: float) -> Record | None:
    """The first trajectory sample in [lo, hi] (host clock) that is within dist_max of (0, 0, 1) with tilt below tilt_max."""
    for i in traj_span(tr, lo, hi):
        if tr["dist"][i] <= dist_max and tr["tilt"][i] < tilt_max:
            return {"t_host_ns": tr["t"][i], "dist_m": tr["dist"][i], "tilt_deg": tr["tilt"][i]}
    return None


def check_demo_crash(f: Record, old_pid: int | None, window: list[Record],
                     before: list[Record] | None = None) -> tuple[dict[str, bool], Record]:
    """Step 2 without the trajectory. window: the records from the injection to 10 s after the ESC is back in GUEST;
    before: every record before it (the ESC's mode when the window starts)."""
    d, s, rec = f["detect"], f["start"], f["recovered"]
    t_inj = (f["rx"] or {}).get("t_mono_ns")
    to_start = secs(guest_ms(d, s))
    initial = esc_mode_at(before or [], 1 << 62, "DISARMED")
    checks = {
        "kicker_CTL_DIED_tier_1": bool(d) and d.get("tier") == 1,
        "new_START_with_a_new_pid": bool(s) and s.get("pid") not in (None, old_pid),
        "new_START_within_2_s_of_CTL_DIED_guest": to_start is not None and to_start <= kh.RESTART_WITHIN_S,
        "kicker_RECOVERED": bool(rec),
        "ESC_in_GUEST_5_s_after_the_injection_host":
            t_inj is not None and esc_mode_at(window, t_inj + int(ESC_GUEST_WITHIN_S * 1e9), initial) == "GUEST",
        "no_QMP_WATCHDOG": not evs(window, "qmp", "WATCHDOG"),
    }
    return checks, {"CTL_DIED_to_START_s_guest": to_start, "new_pid": (s or {}).get("pid"), "old_pid": old_pid,
                    "ESC_mode_when_the_window_starts": initial, "ESC_modes_seen": [m.get("to") for m in kh.esc_modes(window)]}


def check_demo_hang(f: Record, old_pid: int | None, window: list[Record],
                    before: list[Record] | None = None) -> tuple[dict[str, bool], Record]:
    """Step 3 without the trajectory (`before` is only there to match step 2's signature)."""
    h, kill, s, rec = f["detect"], f["kill"], f["start"], f["recovered"]
    clr, safe, back = f["safe_cleared"], f["esc_safe"], f["esc_back"]
    to_start = secs(guest_ms(kill, s))
    back_ms = host_ms(clr, back)
    checks = {
        "kicker_HANG_tier_2": bool(h) and h.get("tier") == 2,
        "ESC_SAFE_reason_guest_safe_state_req_or_esc_cmd_stale":
            bool(safe) and safe.get("reason") in ("guest_safe_state_req", "esc_cmd_stale"),
        "kill_CTL_KILL_REQ_ok": bool(kill) and kill.get("ok") is True,
        "new_START_with_a_new_pid": bool(s) and s.get("pid") not in (None, old_pid),
        "new_START_within_2_s_of_the_kill_guest": to_start is not None and to_start <= kh.RESTART_WITHIN_S,
        "kicker_RECOVERED": bool(rec),
        "SAFE_REQ_CLEARED": bool(clr),
        "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host":
            back_ms is not None and 0 <= back_ms <= kh.BACK_IN_GUEST_WITHIN_MS,
        "no_QMP_WATCHDOG": not evs(window, "qmp", "WATCHDOG"),
    }
    return checks, {"kill_to_START_s_guest": to_start, "SAFE_REQ_CLEARED_to_ESC_GUEST_ms_host": back_ms,
                    "ESC_first_SAFE_reason": (safe or {}).get("reason"), "ESC_back_reason": (back or {}).get("reason"),
                    "beat_age_ms_at_HANG_guest": (h or {}).get("beat_age_ms"),
                    "SAFE_REQ_SET_ok": (f["safe_set"] or {}).get("ok"), "new_pid": (s or {}).get("pid"), "old_pid": old_pid}


def qmp_safe_record(window: list[Record]) -> Record:
    """The ESC record that puts the reason qmp_watchdog in force: a MODE to SAFE with it, or a SAFE_UPGRADED to it."""
    for x in window:
        if x.get("src") != "esc" or x.get("reason") != "qmp_watchdog":
            continue
        if (x.get("event") == "MODE" and x.get("to") == "SAFE") or x.get("event") == "SAFE_UPGRADED":
            return x
    return {}


def check_demo_stall(window: list[Record], t_cmd_ns: int, fid: int) -> tuple[dict[str, bool], Record]:
    """Step 4. window: the records from just before the stall command on; t_cmd_ns: when the runner wrote the command."""
    begin = first(evs(window, "seu-inject", "STALL_BEGIN", fault_id=fid))
    wd = first(evs(window, "qmp", "WATCHDOG"))
    wd_ms = ms(t_cmd_ns, wd.get("t_mono_ns")) if wd else None
    after_wd = after(window, wd) if wd else []
    q = qmp_safe_record(after_wd) or qmp_safe_record(window) if wd else {}
    q_ms = ms(wd.get("t_mono_ns"), q.get("t_mono_ns")) if wd and q else None
    rst = first(evs(after_wd, "qmp", "RESET"))
    first_safe = first([m for m in kh.esc_modes(window) if m.get("to") == "SAFE"])
    checks = {
        "STALL_BEGIN_seen_at_the_host_before_the_WATCHDOG":
            bool(begin) and bool(wd) and begin.get("t_mono_ns", 0) <= wd.get("t_mono_ns", 0),
        "QMP_WATCHDOG_0_8_to_1_5_s_after_the_stall_command_host":
            wd_ms is not None and BITE_WINDOW_MS[0] <= wd_ms <= BITE_WINDOW_MS[1],
        "ESC_SAFE_reason_qmp_watchdog_by_entry_or_upgrade_0_to_300_ms_after_the_event_host":
            q_ms is not None and 0 <= q_ms <= ESC_AFTER_WATCHDOG_MS,
        "QMP_RESET_follows_the_WATCHDOG": bool(rst),
    }
    return checks, {
        "stall_command_to_QMP_WATCHDOG_ms_host": wd_ms,
        "stall_command_to_STALL_BEGIN_ms_host_read_time": ms(t_cmd_ns, begin.get("t_mono_ns")) if begin else None,
        "STALL_BEGIN_to_QMP_WATCHDOG_ms_guest_to_host_via_sync": ms(begin.get("t_guest_host_ns"), wd.get("t_mono_ns")) if begin and wd else None,
        "STALL_BEGIN_to_QMP_WATCHDOG_ms_host_read_times": host_ms(begin, wd),
        "stall_command_to_first_ESC_SAFE_ms_host": ms(t_cmd_ns, first_safe.get("t_mono_ns")) if first_safe else None,
        "first_ESC_SAFE_reason": first_safe.get("reason"),
        "qmp_watchdog_reason_came_by": ("upgrade" if q.get("event") == "SAFE_UPGRADED" else "entry") if q else None,
        "QMP_WATCHDOG_to_the_ESC_qmp_watchdog_record_ms_host": q_ms,
        "QMP_WATCHDOG_to_RESET_ms_host": host_ms(wd, rst),
        "STALL_BEGIN": begin or None,
    }


def check_demo_descent(window: list[Record], wd: Record) -> tuple[dict[str, bool], Record]:
    """Step 5 without the tilt. window: the records from just before the stall command to some time after LANDED."""
    modes = kh.esc_modes(window)
    landed = first([m for m in modes if m.get("to") == "LANDED"])
    t_land = landed.get("t_mono_ns")
    land_s = secs(host_ms(wd, landed))
    stats = [x for x in window if x.get("event") == "STATS"]
    unsafe_stats = [x for x in stats if (x.get("unsafe_cmds") or 0) != 0]
    unsafe_events = [x for x in window if x.get("src") == "esc" and x.get("event") == "UNSAFE_CMD"]
    hand_back = [m for m in modes if m.get("to") == "GUEST" and (t_land is None or m.get("t_mono_ns", 0) <= t_land)]
    safe_entry = first([m for m in modes if m.get("to") == "SAFE"])
    checks = {
        "ESC_LANDED_reason_safe_descent_landed": bool(landed) and landed.get("reason") == "safe_descent_landed",
        "ESC_LANDED_within_30_s_of_the_bite_host": land_s is not None and 0 <= land_s <= LANDED_WITHIN_S,
        "unsafe_cmds_stays_0": bool(stats) and not unsafe_stats and not unsafe_events,
        "no_hand_back_in_the_air": not hand_back,
    }
    touchdown = first(evs(window, "safe-descent", "TOUCHDOWN"))
    return checks, {"QMP_WATCHDOG_to_LANDED_s_host": land_s, "descent_from_ESC_SAFE_t_host_ns": safe_entry.get("t_mono_ns"),
                    "LANDED_t_host_ns": t_land, "stats_records": len(stats), "touchdown": touchdown or None}


def check_demo_boot2(rows: list[Record], up: bool) -> tuple[dict[str, bool], Record]:
    """Step 6 without the banner. rows: the records from the second boot's start-up on."""
    boot = first(evs(rows, "kicker", "BOOT_CAUSE"))
    init = first(evs(rows, "kicker", "SAFE_REQ_INIT"))
    armed = first(evs(rows, "kicker", "WDT_ARMED"))
    ham = first(evs(rows, "flightctl", "HAM_SETUP"))
    conn = first(evs(rows, "flightctl", "KICKER_CONNECTED"))
    checks = {
        "the_guest_booted_again_after_the_reset": up,
        "kicker_BOOT_CAUSE_WATCHDOG_raw_0x1200": boot.get("cause") == "WATCHDOG" and boot.get("raw") == RAW_BOOT_CAUSE_WATCHDOG,
        "kicker_SAFE_REQ_INIT_ok": init.get("ok") is True,
        "kicker_WDT_ARMED_ok_armed_1": armed.get("ok") is True and armed.get("armed") == 1,
        "flightctl_HAM_SETUP_ok": ham.get("ok") is True,
        "flightctl_KICKER_CONNECTED_hello_true": conn.get("hello") is True,
    }
    return checks, {"kicker_BOOT_CAUSE": boot or None, "kicker_SAFE_REQ_INIT": init or None}


def banner_states(records: list[Record]) -> Record:
    """The dashboard's reset banner (EventStateTracker.last_reset) fed with a complete host log, in order: right after
    the QMP WATCHDOG event, and at the end."""
    tracker = dashboard.EventStateTracker()
    out: Record = {"after_the_QMP_WATCHDOG": None, "final": None}
    for x in records:
        tracker.apply(x)
        if out["after_the_QMP_WATCHDOG"] is None and x.get("src") == "qmp" and x.get("event") == "WATCHDOG":
            out["after_the_QMP_WATCHDOG"] = tracker.snapshot_derived()["last_reset"]
    out["final"] = tracker.snapshot_derived()["last_reset"]
    return out


def check_banner(records: list[Record]) -> tuple[dict[str, bool], Record]:
    b = banner_states(records)
    fin = b["final"] or {}
    checks = {"dashboard_reset_banner_shows_WATCHDOG_from_the_event_log":
              fin.get("kind") == "BOOT_CAUSE" and (fin.get("data") or {}).get("cause") == "WATCHDOG"
              and fin.get("host_emulation") is False}
    return checks, {"dashboard_reset_banner": b}


def check_demo_resume(arm: Record) -> dict[str, bool]:
    """Step 7 without the trajectory: the ESC's record that took it out of LANDED."""
    return {"ESC_re_armed_on_the_ground_rearmed_fresh_cmds":
            bool(arm) and arm.get("from") == "LANDED" and arm.get("reason") == "rearmed_fresh_cmds"}


def next_result_path(results_dir: Path) -> Path:
    """results/demo-qemu-N.json with the lowest N that does not exist (a recorded run is never overwritten)."""
    n = 1
    while (results_dir / f"demo-qemu-{n}.json").exists():
        n += 1
    return results_dir / f"demo-qemu-{n}.json"


# ---------------------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------------------
class Demo(kh.Kh):
    """kh.Kh with its own steps; a step's trajectory-based checks wait until the simulator has stopped."""

    def __init__(self, console: Any, boot_timeout: float, shm: str, raw_dir: Path, qmp_path: str, tag: str) -> None:
        super().__init__(console, boot_timeout, shm, raw_dir, qmp_path)
        self.tag = tag
        self.pending: dict[str, Record] = {}

    def new_sim(self) -> kh.KhSim:
        self.sim = kh.KhSim(self.tag, 3000.0, self.shm, self.raw_dir, self.qmp_path)
        if not self.sim.wait(lambda r: r.get("event") == "STATS", 60.0):
            raise RuntimeError("the simulator did not start")
        return self.sim

    def stage(self, n: str, checks: dict[str, bool], keys: list[str], outputs: dict[str, Any],
              deferred: list[Deferred] | None = None, **extra: Any) -> None:
        self.pending[n] = {"checks": checks, "keys": keys, "outputs": outputs, "deferred": deferred or [], "extra": extra}
        bad = [k for k, v in checks.items() if not v]
        print(f"step {n} ran: {len(checks)} checks now, {len(deferred or [])} after the run"
              + (f"; failing already: {bad}" if bad else ""), flush=True)

    def settle(self, ctx: dict[str, Any]) -> None:
        """Run the deferred checks (trajectory, complete log) and record every step."""
        for n in ORDER:
            p = self.pending.get(n)
            if p is None:
                if n not in self.steps:
                    self.skip(n, STEP_TITLES[n], "not reached")
                continue
            measured: Record = {}
            for fn in p["deferred"]:
                c, info = fn(ctx)
                p["checks"].update(c)
                measured.update(info)
            if measured:
                p["extra"]["measured_after_the_run"] = measured
            self.record(n, STEP_TITLES[n], p["checks"], p["keys"], p["outputs"], **p["extra"])


def keys_of(*recs: Record) -> list[str]:
    return [json.dumps(x, separators=(",", ":")) for x in recs if x]


def step1(r: Demo) -> bool:
    sim = r.new_sim()
    r.guest["files"] = r.sh("ls -l /system/lib/libham.so.2 ham hamctrl slay kicker flightctl seu-inject wdtctl")[0]
    r.guest["id"] = r.sh("id")[0]
    setup = r.bring_up("1")
    mark = sim.mark()
    r.start_fc("1")
    start = sim.wait_ev("flightctl", "START", 30.0, mark)
    arm = sim.wait_esc_guest(30.0, mark)
    t_arm = arm.get("t_mono_ns") or time.monotonic_ns()
    t_end = t_arm + int(HOVER_S * 1e9)
    fcq.sleep_until(t_end + 100_000_000)
    host = sim.records()[:]
    ring = [x for x in host if x.get("src") in ("kicker", "flightctl", "esc")]
    boot = first(evs(host, "kicker", "BOOT_CAUSE"))
    lp = first(evs(host, "kicker", "LEAST_PRIV"))
    ham = first(evs(host, "flightctl", "HAM_SETUP"))
    conn = first(evs(host, "flightctl", "KICKER_CONNECTED"))
    reg = first(evs(host, "kicker", "CTL_REGISTERED"))
    armed = first(evs(host, "kicker", "WDT_ARMED"))
    checks = {
        "kicker_LEAST_PRIV_ok_io_errno_1": lp.get("ok") is True and lp.get("io_errno") == 1,
        "kicker_BOOT_CAUSE_NORMAL": boot.get("cause") == "NORMAL",
        "flightctl_HAM_SETUP_ok": ham.get("ok") is True,
        "HAM_SETUP_death_restart_hb_kill_all_added": all(ham.get(k) == "added" for k in kh.HAM_CONDITIONS),
        "flightctl_KICKER_CONNECTED_hello_true": conn.get("hello") is True,
        "kicker_CTL_REGISTERED_with_flightctls_pid": bool(reg) and bool(start) and reg.get("pid") == start.get("pid"),
        "kicker_WDT_ARMED_ok_armed_1": armed.get("ok") is True and armed.get("armed") == 1,
        "ESC_reaches_GUEST": bool(arm),
    }
    ev_checks, ev_info = check_hover_events(host, t_arm, t_end)
    checks.update(ev_checks)

    def pose(ctx: Record) -> tuple[dict[str, bool], Record]:
        c, info = pose_check(ctx["tr"], t_end, HOVER_DIST_M, HOVER_TILT_DEG, "at_the_end_of_the_10_s")
        up = first_within(ctx["tr"], t_arm, t_end, HOVER_DIST_M, HOVER_TILT_DEG)
        info["first_within_0_10_m_and_5_deg_after_the_ESC_GUEST_s_host"] = None if up is None else round((up["t_host_ns"] - t_arm) / 1e9, 3)
        return c, info

    r.stage("1", checks, keys_of(boot, lp, ham, conn, start, reg, armed, arm),
            {"setup_console": setup["console"], "ls": r.guest["files"], "devices": setup["devices"],
             "host_log_records": [x for x in ring if x.get("event") != "STATS"]},
            [pose], esc_GUEST_after_START_ms_host=host_ms(start, arm), wdt_boot_cause_from_the_driver=setup["wdt_boot_cause"],
            t_ESC_GUEST_host_ns=arm.get("t_mono_ns"), hover_window_end_host_ns=t_end, unexpected_records=ev_info["unexpected_records"])
    return all(checks.values())


def fault_demo_step(r: Demo, n: str, kind: str, fid: int, checker: Callable[..., tuple[dict[str, bool], Record]]) -> bool:
    """Steps 2 and 3: inject, follow, and wait until 10 s after the ESC is back in GUEST."""
    sim = r.sim
    assert sim is not None
    if not r.alive():
        r.stage(n, {"the_system_is_alive_before_the_injection": False}, [], {})
        return False
    mark = sim.mark()
    before = sim.records()[:mark]
    f, result, rows, text = r.fault_step(n, kind, fid)
    old_pid = r.faults[-1]["old_pid"]
    t_inj = (f["rx"] or {}).get("t_mono_ns") or time.monotonic_ns()
    t_back = back_in_guest_ns(f)
    t_check = (t_back if t_back is not None else t_inj) + int(AFTER_FAULT_S * 1e9)
    fcq.sleep_until(t_check + 100_000_000)
    window = sim.records()[mark:]
    checks, info = checker(f, old_pid, window, before)
    checks = {"injection_ok_true": result.get("ok") is True, **checks}
    checks["FAULT_RX_seen"] = bool(f["rx"])

    def pose(ctx: Record) -> tuple[dict[str, bool], Record]:
        c, i = pose_check(ctx["tr"], t_check if t_back is not None else None, RECOVER_DIST_M, None,
                          "10_s_after_the_ESC_is_back_in_GUEST")
        return c, i

    fi = kh.fault_info(f)
    r.stage(n, checks, keys_of(f["rx"], f["detect"], f["kill"], f["start"], f["recovered"], f["esc_safe"], f["esc_back"]),
            {"seu_inject": text, "host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")]},
            [pose], measured=info, reported=fi, injection=result, t_check_host_ns=t_check)
    # the next fault comes 1 s after the instant checked here
    fcq.sleep_until(t_check + int(NEXT_FAULT_AFTER_CHECK_S * 1e9))
    return all(checks.values())


def step4(r: Demo) -> tuple[bool, Record]:
    """The stall: as root, `seu-inject stall -d 3000`, written to the serial console without waiting for a prompt."""
    sim, c = r.sim, r.console
    assert sim is not None
    if not r.alive():
        r.stage("4", {"the_system_is_alive_before_the_stall": False}, [], {})
        return False, {}
    r.wait_guest_mode(15.0)
    mark = sim.mark()
    console_mark = c.size()
    command = f"./seu-inject stall -d {STALL_DURATION_MS} -i {STALL_ID} > /tmp/stall.out 2>&1 &"
    t_cmd = time.monotonic_ns()
    c.send(command + "\n")
    wd = sim.wait_ev("qmp", "WATCHDOG", 8.0, mark)
    rst = sim.wait_ev("qmp", "RESET", 6.0, mark)
    window = sim.records()[mark:]
    checks, info = check_demo_stall(window, t_cmd, STALL_ID)
    r.bites.append({"step": "4", "t_watchdog_host_ns": wd.get("t_mono_ns"), "t_reset_host_ns": rst.get("t_mono_ns"),
                    "booted_again": False})
    begin = info.pop("STALL_BEGIN")
    r.stage("4", checks, keys_of(begin, wd, rst, qmp_safe_record(window)),
            {"command": command, "host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")]},
            measured=info, t_stall_command_host_ns=t_cmd)
    return all(checks.values()), {"mark": mark, "console_mark": console_mark, "wd": wd, "rst": rst, "t_cmd": t_cmd}


def step5(r: Demo, ctx: Record) -> bool:
    sim = r.sim
    assert sim is not None
    wd = ctx["wd"]
    if not wd:
        r.stage("5", {"there_was_a_bite_to_land_after": False}, [], {})
        return False
    landed = sim.wait(lambda x: x.get("src") == "esc" and x.get("event") == "MODE" and x.get("to") == "LANDED",
                      LANDED_WITHIN_S + 5.0, ctx["mark"])
    time.sleep(0.5)
    window = sim.records()[ctx["mark"]:]
    checks, info = check_demo_descent(window, wd)
    lo, hi = info["descent_from_ESC_SAFE_t_host_ns"], info["LANDED_t_host_ns"]

    def tilt(c: Record) -> tuple[dict[str, bool], Record]:
        tr = c["tr"]
        span = traj_span(tr, lo, hi) if lo is not None and hi is not None else range(0)
        top = max((tr["tilt"][i] for i in span), default=None)
        return ({"tilt_below_20_deg_during_the_descent": top is not None and top < DESCENT_TILT_MAX_DEG},
                {"descent_max_tilt_deg": top, "descent_samples": len(span)})

    r.stage("5", checks, keys_of(landed, info["touchdown"] or {}),
            {"host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")]},
            [tilt], measured=info)
    return all(checks.values())


def step6(r: Demo, ctx: Record) -> tuple[bool, Record]:
    sim, c = r.sim, r.console
    assert sim is not None
    up = bool(ctx["rst"]) and r.wait_boot(ctx["console_mark"])
    if r.bites:
        r.bites[-1]["booted_again"] = up
    if not up:
        r.stage("6", {"the_guest_booted_again_after_the_reset": False}, [], {})
        return False, {}
    time.sleep(0.3)
    mark2 = sim.mark()
    setup = r.bring_up("2")
    mark3 = r.start_fc("2")
    start = sim.wait_ev("flightctl", "START", 30.0, mark3)
    arm = sim.wait_esc_guest(120.0, mark3)
    time.sleep(0.3)
    rows = sim.records()[mark2:]
    checks, info = check_demo_boot2(rows, up)
    boot = info["kicker_BOOT_CAUSE"] or {}
    info["RESET_to_kicker_BOOT_CAUSE_ms_host"] = host_ms(ctx["rst"], boot)
    info["flags_word_in_shm_after_the_ESC_re_armed"] = kh.peek_flags(r.shm)

    def banner(cx: Record) -> tuple[dict[str, bool], Record]:
        return check_banner(cx["records"])

    r.stage("6", checks, keys_of(boot, info["kicker_SAFE_REQ_INIT"] or {}, first(evs(rows, "kicker", "WDT_ARMED")),
                                 first(evs(rows, "flightctl", "HAM_SETUP")), first(evs(rows, "flightctl", "KICKER_CONNECTED"))),
            {"setup_console": setup["console"], "host_log_records": [x for x in rows if x.get("event") not in ("STATS", "FEATURES")]},
            [banner], measured={k: v for k, v in info.items() if k not in ("kicker_BOOT_CAUSE", "kicker_SAFE_REQ_INIT")},
            wdt_boot_cause_from_the_driver=setup["wdt_boot_cause"])
    return all(checks.values()), {"start": start, "arm": arm}


def step7(r: Demo, ctx: Record) -> bool:
    arm = ctx["arm"]
    if not arm:
        r.stage("7", {"the_ESC_re_armed": False}, [], {})
        return False
    t_arm = arm["t_mono_ns"]
    t_end = t_arm + int(RESUME_WITHIN_S * 1e9)
    fcq.sleep_until(t_end + 500_000_000)
    checks = check_demo_resume(arm)

    def pose(cx: Record) -> tuple[dict[str, bool], Record]:
        tr = cx["tr"]
        hit = first_within(tr, t_arm, t_end, HOVER_DIST_M, HOVER_TILT_DEG)
        end = traj_at(tr, t_end)
        return ({"back_within_0_10_m_of_0_0_1_with_tilt_below_5_deg_within_20_s_of_the_re_arm": hit is not None},
                {"re_arm_to_back_at_0_0_1_s_host": None if hit is None else round((hit["t_host_ns"] - t_arm) / 1e9, 3),
                 "pose_20_s_after_the_re_arm": end})

    r.stage("7", checks, keys_of(arm), {"re_arm_record": arm}, [pose], t_re_arm_host_ns=t_arm)
    return all(checks.values())


def run_all(r: Demo) -> None:
    step1(r)  # a failed step is recorded; the run goes on while the system is alive
    if not r.alive():
        raise kh.Abort("after step 1 a program is gone or the guest does not answer")
    for n, kind, fid, checker in (("2", "crash", CRASH_ID, check_demo_crash), ("3", "hang", HANG_ID, check_demo_hang)):
        fault_demo_step(r, n, kind, fid, checker)
        if not r.alive():
            raise kh.Abort(f"after step {n} a program is gone or the guest does not answer")
    _, ctx = step4(r)
    if not ctx or not ctx["wd"]:
        for n in ("5", "6", "7"):
            r.skip(n, STEP_TITLES[n], "step 4 did not end in a bite")
        return
    step5(r, ctx)
    _, ctx6 = step6(r, ctx)
    if not ctx6:
        r.skip("7", STEP_TITLES["7"], "step 6 did not end in a second boot")
        return
    step7(r, ctx6)


def finish(r: Demo) -> tuple[Record, dict[str, Any]]:
    """Stop the simulator, read its log and trajectory, run the deferred checks and record every step."""
    sim_out = kh.finish_sim(r)
    tr = traj_columns(r.sim.traj()) if r.sim is not None else traj_columns([])
    r.settle({"tr": tr, "records": sim_out["records"]})
    return sim_out, tr


def execute(args: argparse.Namespace, raw_dir: Path, tag: str) -> Record:
    import mujoco  # the simulator needs it; fail before booting if this Python does not have it

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as fh:
        fh.truncate(4 * 1024 * 1024)
    raw_dir.mkdir(parents=True, exist_ok=True)

    def git(*cmd: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *cmd], capture_output=True, text=True).stdout.strip()

    image = Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image"))
    fresh = REPO / "build" / "image-demo"
    fcq.fresh_image(image, fresh)
    code = {"commit": git("rev-parse", "--short", "HEAD"),
            "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "apps", "drivers", "include", "tools", "scripts", "host"),
            **{"sha256_" + p.name: kh.sha256(p) for p in (
                REPO / "apps" / "kicker" / "kicker", REPO / "apps" / "flightctl" / "flightctl",
                REPO / "apps" / "seu-inject" / "seu-inject", REPO / "drivers" / "devp-ivshmem" / "devp-ivshmem",
                REPO / "drivers" / "wdt-i6300esb" / "wdt-i6300esb")},
            **{"sha256_source_" + p.name: kh.sha256(p) for p in (
                Path(__file__).resolve(), REPO / "apps" / "kicker" / "test" / "run_kh_qemu.py",
                REPO / "apps" / "kicker" / "kicker_qnx.c", REPO / "apps" / "flightctl" / "flightctl_qnx.c",
                REPO / "apps" / "seu-inject" / "seu_inject.c")},
            "image_sha256": {n: kh.sha256(image / "output" / n) for n in fcq.IMAGE_FILES}}
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M", TETHER_IMAGE_DIR=str(fresh))
    started_utc = dt.datetime.now(dt.timezone.utc)
    t0_wall, t0_mono = time.time(), time.monotonic()
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = kh.TimedConsole(proc)
    r = Demo(console, args.boot_timeout, args.shm, raw_dir, args.qmp, tag)

    aborted: str | None = None
    sim_out: Record = {"records": [], "stalls": [], "gaps": [], "trace_info": {}, "summary": {}, "exit_status": None}
    try:
        if console.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
            raise kh.Abort("the guest did not finish its start-up")
        console.send("\n")
        time.sleep(1.0)
        r.guest["uname"] = r.sh("uname -a")[0]
        r.sh("cd /system/bin")
        run_all(r)
    except kh.Abort as err:
        aborted = f"stopped: {err}"
        print(aborted)
    except Exception as err:  # noqa: BLE001  keep the evidence gathered so far, whatever went wrong
        aborted = "harness error: " + repr(err)
        print("aborted:", aborted)
        import traceback
        traceback.print_exc()
    finally:
        try:
            sim_out, tr = finish(r)
        except Exception as err:  # noqa: BLE001
            aborted = (aborted + "; " if aborted else "") + "finish error: " + repr(err)
            print("finish failed:", repr(err))
            import traceback
            traceback.print_exc()
            tr = traj_columns([])
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / f"kh-{tag}-serial.txt").write_text(console.text(), encoding="utf-8")
        for leftover in (args.shm, args.qmp):
            if os.path.exists(leftover):
                os.unlink(leftover)

    for n in ORDER:
        if n not in r.steps:
            r.steps[n] = {"title": STEP_TITLES[n], "result": "not run", "why": aborted or "not reached"}
    records = sim_out["records"]
    qmp = [x for x in records if x.get("src") == "qmp"]
    watchdogs = [x for x in qmp if x["event"] == "WATCHDOG"]
    passed = sum(r.steps[n]["result"] == "pass" for n in ORDER)
    faults = [{k: v for k, v in f.items() if k != "_f"} for f in r.faults]
    stats = [x for x in records if x.get("event") == "STATS"]
    trace_rows = (sim_out.get("trace_info") or {}).get("rows")
    last_stats = stats[-1] if stats else {}
    result: Record = {
        "label": args.label, "qemu_version": qemu_version, "sdp_version": args.sdp_version, "mujoco_version": mujoco.__version__,
        "guest_uname": r.guest.get("uname", ""), "code": code, "run_tag": tag,
        "transport": "ivshmem-plain, polling; host/sim/sim_bridge.py at 500 Hz (--publish-every 2), ESC staleness 300 ms, QMP",
        "pass_rules": "docs/decisions.md DEMO-01; how they are measured: module docstring of tools/demo/run_demo_qemu.py",
        "users": {"kicker": f"{kh.K_UID}:{kh.SHARED_GID}", "flightctl": f"{kh.F_UID}:{kh.F_GID}",
                  "kicker_command": "kicker -u 1001 -g 1000 -c 1000 (no other option)",
                  "flightctl_command": f"flightctl -H -u {kh.F_UID} -g {kh.F_GID} -v",
                  "stall_command": f"seu-inject stall -d {STALL_DURATION_MS} -i {STALL_ID} (as root, inside QNX; STALL-01)"},
        "timing_note": "QEMU/KVM nested in WSL2; one run, comparisons only; 'host' = the simulator's/runner's monotonic clock, "
                       "'guest' = QNX CLOCK_MONOTONIC stamps, 'guest->host via sync' = tether_sync conversion; never mixed in one number",
        "run": {"started_utc": started_utc.isoformat(timespec="seconds"),
                "ended_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "wall_clock_s": round(time.time() - t0_wall, 1), "monotonic_s": round(time.monotonic() - t0_mono, 1)},
        "passed": f"{passed} of {len(ORDER)}", "summary": {n: r.steps[n]["result"] for n in ORDER}, "aborted": aborted,
        "fault_ids": {"crash": CRASH_ID, "hang": HANG_ID, "stall": STALL_ID},
        "reported_no_limit": {
            "winning_ESC_reason_in_step_3": next((f.get("esc_first_SAFE_reason") for f in faults if f["step"] == "3"), None),
            "ESC_missed_frames_at_least_2_ms_at_the_last_STATS": {
                "missed_frames": last_stats.get("missed_frames"), "host_steps_in_the_trace": trace_rows,
                "note": "counted by the ESC over the whole run, both boots; no limit"},
            "qmp_WATCHDOG_events_in_the_run": len(watchdogs),
            "qmp_WATCHDOG_events_expected": 1,
            "qmp_events_other_than_WATCHDOG_RESET_DISCONNECTED": [x for x in qmp if x["event"] not in ("WATCHDOG", "RESET", "DISCONNECTED")],
            "per_fault_numbers_steps_2_and_3": "see `faults` (one entry per injected fault, every time with its clock)"},
        "faults": faults,
        "vm_stalls_over_100_ms": sim_out["stalls"],
        "command_gaps_of_5_or_more_host_steps": sim_out["gaps"],
        "step_trace": sim_out["trace_info"],
        "steps": {n: r.steps[n] for n in ORDER},
        "setup": {k: v for k, v in r.instances.items() if k.startswith("setup-")},
        "guest": {"files": r.guest.get("files", ""), "id": r.guest.get("id", "")},
        "bites": r.bites,
        "qmp_events_read_by_the_simulator": [{"event": x["event"], "t_host_ns": x["t_mono_ns"], "data": x.get("data")} for x in qmp],
        "simulator": {"args": r.sim.args if r.sim else None, "exit_status": sim_out["exit_status"], "summary": sim_out["summary"],
                      "complete_host_log": fcq.rel(r.sim.log_path) if r.sim else None,
                      "trajectory": fcq.rel(r.sim.traj_path) if r.sim else None},
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    result["pass"] = aborted is None and passed == len(ORDER)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-demo.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-demo")
    ap.add_argument("--json", default=None, help="result file (default: the next free results/demo-qemu-N.json)")
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="transcripts and logs (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    out_path = Path(args.json) if args.json else next_result_path(REPO / "results")
    if out_path.exists():
        print(f"{out_path.name} exists already; move it away or pass another --json (a recorded run is not overwritten)")
        return 2
    import mujoco  # noqa: F401  fail before booting if this Python does not have it
    tag = re.sub(r"[^A-Za-z0-9_.-]", "-", out_path.stem)
    result = execute(args, Path(args.raw_dir), tag)
    fcq.write_json(result, out_path)
    print("summary:", result["summary"])
    print("passed:", result["passed"], "| pass:", result["pass"])
    rep = result["reported_no_limit"]
    print("QMP WATCHDOG events:", rep["qmp_WATCHDOG_events_in_the_run"], "| other QMP events:", rep["qmp_events_other_than_WATCHDOG_RESET_DISCONNECTED"])
    print("VM stalls over 100 ms:", json.dumps(result["vm_stalls_over_100_ms"]))
    print("long command gaps:", json.dumps([(g["label"], g["gap_steps"]) for g in result["command_gaps_of_5_or_more_host_steps"]]))
    print("wrote", fcq.rel(out_path))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
