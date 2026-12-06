#!/usr/bin/env python3
"""kicker + HAM + flightctl on QNX in QEMU, scripted: the nine steps of docs/decisions.md KH-01, run once.

Boots the image through scripts/run-qemu.sh. The host simulator (`host/sim/sim_bridge.py --publish-every 2
--pace realtime --qmp ...`, ESC staleness timeout 300 ms on, per-step trace on) runs for the whole run and is the
only QMP client: it enters SAFE with reason `qmp_watchdog` on the WATCHDOG event, and every QMP event the run needs
(WATCHDOG, RESET) is read from its log with its host arrival time. The runner has no QMP connection of its own,
because QEMU takes one client at a time.

Users in the guest image (numeric ids; the names are the default mkqnximage ones):
  K = 1001:1001 ("user1")   kicker's user. `wdt-i6300esb -u 1001 -g 1001` (mode 0600): only K can open /dev/wdt0.
  F = 1000:1000 ("qnxuser") flightctl's user.
  shared group 1000          `devp-ivshmem -g 1000` (mode 0660). Neither program calls setgroups(), so a process has
                             one group only: the kicker is `kicker -u 1001 -g 1000 -c 1000`, i.e. K's user id with the
                             shared group as its primary group (K's own group 1001 could not open /dev/tether0).
  flightctl is `flightctl -H -u 1000 -g 1000 -v`: no -K, so the default kill command of HAM's hb_missed action is used
  (`/system/bin/slay -s KILL flightctl`, the path in the image).

Boot 1 = steps 1 to 6, ending in the bite of step 6. Boot 2 = steps 7 to 9 (HAM, kicker started with `-b 10000`),
ending in the bite of step 9. Boot 3 = kicker only (BOOT_CAUSE after the second bite), then QEMU is quit. A kicker is
never restarted on an armed watchdog (KD-01). Nothing here sets the LOCK bit, and no stall is injected (STALL-01).

Pass rules: the table in docs/decisions.md KH-01 with step 4 as changed by KH-01a (ESC SAFE reason
`guest_safe_state_req` or `esc_cmd_stale`; the winning reason is reported for each hang), copied as checks. They are
fixed before the run and are not changed by this script. The kicker clears safe_state_req once at start-up
(SAFE_REQ_INIT, decision B in the KH-01 rehearsal findings); the runner reports that event and does not check it.
Also reported, no limit (THRESH-02a): CTL_DIED / CTL_KILL_REQ to RECOVERED (guest clock), n/p50/p99/max for steps 3-5
and for step 8 separately, next to the same anchors to the new START. Also reported (not a rule): the parameters each
KICKER_START event states (`-G` is never passed, so the kicker's built-in grace is the one in force; THRESH-02a set it
to 286 ms) and every KICKS_WITHHELD event with its reason, so a `grace_expired` in steps 3-5 is visible at a glance.
A step that fails is recorded and the run goes on while the system is still alive and no unexpected
bite has happened; a step that cannot run (no second boot) is recorded "not run". The checks that make a rule exact
are named in the JSON, so a failed check shows which clause failed.

How the rules are measured (fixed before the run):
  - Every event of the kicker and of flightctl is read from the simulator's host log: the ring record, with the host
    time at which the simulator read it (`t_mono_ns`, host clock), the guest's own stamp (`t_guest_ns`) and the stamp
    converted through the tether_sync records (`t_guest_host_ns`). Times between two guest events use the guest stamps
    ("guest"), times between a guest and a host event use `t_guest_host_ns` ("guest->host via sync"), times between two
    host events use the host clock ("host"). They are never mixed in one number (CLOCK-01).
  - The injection time of a fault is the host time at which the simulator read the controller's FAULT_RX record.
  - Step 3 "within 2 s": CTL_DIED to the new START, guest stamps. Step 4 "within 2 s of the kill": CTL_KILL_REQ to the
    new START, guest stamps. "ESC back in GUEST within 5 s (host)": from the kicker's SAFE_REQ_CLEARED to the ESC's MODE
    record to GUEST, both as read by the simulator (host clock); the time from the kill and from the injection are
    reported next to it.
  - Step 6 "0.8-1.5 s after the kicker's last kick": the kicker logs no kicks, so the clock starts at its
    KICKS_WITHHELD event (guest stamp converted through sync). The last kick is at most one kick period (50 ms)
    earlier. The same value on the simulator's read time of that record is reported next to it.
  - Step 9 "after the kill command": the host time at which the runner sends the `slay` line to the serial console.
  - Step 8 "within 5 s of the hang": FAULT_HANG record to the new START, guest stamps.
  - "no QMP WATCHDOG" means none between the injection and the end of that fault's follow-up window.
  - Tier-2 faults that escalated to a bite: faults of steps 4, 5 and 8 with a WATCHDOG in their window. Target 0.
  - VM stalls over 100 ms (EVID-02) are flagged and never excluded: host clock, the simulator's STATS gaps, HOST_LAG
    records and the per-step trace's host-step gaps. Gaps of 5 host steps or more between fresh commands are listed
    with their length, host time and guest time, and labelled `fault_gap`, `bite_reboot` or `guest_pause` (PAUSE-01).

Timings are "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks. One boot sequence, one run.

Build first: `make -C apps/kicker apps/flightctl apps/seu-inject` and the drivers and tools, then `./tether build`.
Run with the Python that has MuJoCo: `.venv/bin/python apps/kicker/test/run_kh_qemu.py`.
Exit code 0 only if all 9 steps pass.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import os
import platform
import re
import signal
import subprocess
import struct
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
for sub in (("tools", "envcheck"), ("tools", "killtest"), ("tools", "wdtctl"), ("host", "qmp"), ("host", "bridge"),
            ("apps", "flightctl", "test")):
    sys.path.insert(0, str(REPO.joinpath(*sub)))
import analyze_missed_frames as amf  # noqa: E402
import run_fc_qemu as fcq  # noqa: E402
from run_a import TimedConsole  # noqa: E402
from run_wdt_qemu import Run, key_lines, last_event, sha256  # noqa: E402

K_UID, K_GID = 1001, 1001          # the kicker's user (user1); owns /dev/wdt0
F_UID, F_GID = 1000, 1000          # flightctl's user (qnxuser)
SHARED_GID = 1000                  # group of /dev/tether0 and the kicker's primary group
SLAY = "/system/bin/slay"
BEAT_TIMEOUT_MS = 300
HAM_CONDITIONS = ("death_cond", "restart_action", "hb_cond", "kill_action")
RESTART_WITHIN_S = 2.0
HAM_RESTART_WITHIN_S = 5.0
BACK_IN_GUEST_WITHIN_MS = 5000.0
ESC_AFTER_WITHHELD_MS = 300.0
BITE_WINDOW_MS = (800.0, 1500.0)
STALL_MS = 100.0
LONG_GAP_STEPS = 5
FOLLOW_S = 12.0                    # how long to wait for a fault to be recovered
CLEAN_WINDOW_S = 11.0              # step 6 starts this long after the last recovery (kicker window: 10 s)
STEP_TITLES = {
    "1": "start-up", "2": "steady flight 20 s", "3": "crash x3 (tier 1)", "4": "hang x3 (tier 2)",
    "5": "overrun (tier 2)", "6": "too many recoveries: tier 3, the bite", "7": "second boot",
    "8": "HAM backstop", "9": "kicker death (KD-01)",
}
Record = dict[str, Any]


# ---------------------------------------------------------------------------------------------------------
# Pure helpers and checks (no guest, no simulator), so that they can be tried with made-up records.
# ---------------------------------------------------------------------------------------------------------
def evs(records: list[Record], src: str, event: str, **match: Any) -> list[Record]:
    return [r for r in records if r.get("src") == src and r.get("event") == event
            and all(r.get(k) == v for k, v in match.items())]


def first(records: list[Record]) -> Record:
    return records[0] if records else {}


def pos(records: list[Record], rec: Record) -> int | None:
    """Index of this very record (identity), None if it is not in the list."""
    for i, r in enumerate(records):
        if r is rec:
            return i
    return None


def after(records: list[Record], anchor: Record) -> list[Record]:
    """The records after this one in the list (all of them if there is no anchor)."""
    if not anchor:
        return list(records)
    i = pos(records, anchor)
    return [] if i is None else records[i + 1:]


def ms(a: int | float | None, b: int | float | None) -> float | None:
    """b - a in milliseconds for two nanosecond stamps; None if either is missing."""
    if a is None or b is None:
        return None
    return round((b - a) / 1e6, 3)


def host_ms(a: Record, b: Record) -> float | None:
    """Host clock: the simulator's read times of two records."""
    return ms(a.get("t_mono_ns"), b.get("t_mono_ns")) if a and b else None


def guest_ms(a: Record, b: Record) -> float | None:
    """Guest clock: the two records' own guest stamps."""
    return ms(a.get("t_guest_ns"), b.get("t_guest_ns")) if a and b else None


def synced_ms(a: Record, b: Record) -> float | None:
    """Guest -> host via sync: both stamps converted to the host clock."""
    return ms(a.get("t_guest_host_ns"), b.get("t_guest_host_ns")) if a and b else None


def secs(x: float | None) -> float | None:
    return None if x is None else x / 1000.0


def percentile(values: list[float], q: float) -> float | None:
    return fcq.percentile(values, q)


def peek_flags(shm: str) -> int | None:
    """The guest's flags word (offset 24 of the bridge header; bit 0 is safe_state_req), read from the shared file.
    Diagnostic only: nothing is written."""
    try:
        with open(shm, "rb") as fh:
            fh.seek(24)
            return struct.unpack("<I", fh.read(4))[0]
    except (OSError, struct.error):
        return None


def spread(values: list[float | None]) -> Record:
    """n, p50, p99 and max of the numbers that exist (nearest rank)."""
    v = [float(x) for x in values if x is not None]
    return {"n": len(v), "p50": percentile(v, 50), "p99": percentile(v, 99), "max": max(v) if v else None,
            "min": min(v) if v else None, "values": [round(x, 3) for x in v]}


def esc_modes(records: list[Record]) -> list[Record]:
    return [r for r in records if r.get("src") == "esc" and r.get("event") == "MODE"]


def ham_ok(ham: Record) -> bool:
    return bool(ham) and ham.get("ok") is True and all(ham.get(k) in ("added", "exists") for k in HAM_CONDITIONS)


def follow(host: list[Record], fid: int, kind: str) -> Record:
    """Everything one fault set off, from the records read from before the injection on.

    kind: crash, hang or overrun. Order matters: each named record is the first one after the FAULT_RX record."""
    rx = first(evs(host, "flightctl", "FAULT_RX", fault_id=fid))
    tail = after(host, rx) if rx else []
    detect_name = {"crash": "CTL_DIED", "hang": "HANG", "overrun": "OVERRUN"}[kind]
    own = {"crash": "FAULT_CRASH", "hang": "FAULT_HANG", "overrun": "FAULT_OVERRUN_BEGIN"}[kind]
    f: Record = {
        "rx": rx, "kind": kind, "fault_id": fid, "own": first(evs(tail, "flightctl", own, fault_id=fid)),
        "detect": first(evs(tail, "kicker", detect_name)), "safe_set": first(evs(tail, "kicker", "SAFE_REQ_SET")),
        "kill": first(evs(tail, "kicker", "CTL_KILL_REQ")), "start": first(evs(tail, "flightctl", "START")),
        "ham_setup": first(evs(tail, "flightctl", "HAM_SETUP")), "registered": first(evs(tail, "kicker", "CTL_REGISTERED")),
        "recovered": first(evs(tail, "kicker", "RECOVERED")), "safe_cleared": first(evs(tail, "kicker", "SAFE_REQ_CLEARED")),
        "withheld": first(evs(tail, "kicker", "KICKS_WITHHELD")), "watchdog": first(evs(tail, "qmp", "WATCHDOG")),
        "kicker_lost": first(evs(tail, "flightctl", "KICKER_LOST")),
    }
    modes = esc_modes(tail)
    safe = first([m for m in modes if m.get("to") == "SAFE"])
    f["esc_safe"] = safe
    back = first([m for m in after(modes, safe) if m.get("to") == "GUEST"]) if safe else {}
    f["esc_back"] = back
    f["escalated_to_a_bite"] = bool(f["watchdog"])
    return f


def fault_info(f: Record) -> Record:
    """The per-fault numbers of KH-01 'Reported, no limit', each with its clock."""
    rx, det, rec, start, kill = f["rx"], f["detect"], f["recovered"], f["start"], f["kill"]
    anchor = kill or det  # CTL_KILL_REQ (hang, overrun) or CTL_DIED (crash)
    return {
        "fault_id": f["fault_id"], "kind": f["kind"],
        "injection_to_detection_ms_host": host_ms(rx, det),
        "injection_to_detection_ms_guest": guest_ms(rx, det),
        "injection_to_RECOVERED_ms_host": host_ms(rx, rec),
        "injection_to_RECOVERED_ms_guest": guest_ms(rx, rec),
        "injection_to_new_START_ms_host": host_ms(rx, start),
        "restart_anchor": ("CTL_KILL_REQ" if kill else "CTL_DIED") if anchor else None,
        "restart_time_anchor_to_new_START_ms_guest": guest_ms(anchor, start) if anchor else None,
        "restart_time_anchor_to_new_START_ms_guest_to_host_via_sync": synced_ms(anchor, start) if anchor else None,
        "restart_time_anchor_to_new_START_ms_host_read_times": host_ms(anchor, start) if anchor else None,
        # the kicker leaves GRACE only after the new controller has 100 ms of healthy beats, so a grace window has to
        # cover this number, not only anchor -> START (both anchor and RECOVERED are kicker events: one guest clock)
        "restart_time_anchor_to_RECOVERED_ms_guest": guest_ms(anchor, rec) if anchor else None,
        "restart_time_anchor_to_RECOVERED_ms_guest_to_host_via_sync": synced_ms(anchor, rec) if anchor else None,
        "restart_time_anchor_to_RECOVERED_ms_host_read_times": host_ms(anchor, rec) if anchor else None,
        "kicker_recovery_ms_reported_by_the_kicker_guest": (rec or {}).get("recovery_ms"),
        "beat_age_ms_at_HANG_guest": (det or {}).get("beat_age_ms") if f["kind"] == "hang" else None,
        "esc_first_SAFE_reason": (f["esc_safe"] or {}).get("reason"),
        "ESC_SAFE_ahead_of_the_kicker_SAFE_REQ_SET_ms_host": host_ms(f["esc_safe"], f["safe_set"]),
        "esc_back_in_GUEST_reason": (f["esc_back"] or {}).get("reason"),
        "SAFE_REQ_CLEARED_to_ESC_GUEST_ms_host": host_ms(f["safe_cleared"], f["esc_back"]),
        "kill_to_ESC_GUEST_ms_host": host_ms(kill, f["esc_back"]),
        "injection_to_ESC_GUEST_ms_host": host_ms(rx, f["esc_back"]),
        "injection_to_ESC_SAFE_ms_host": host_ms(rx, f["esc_safe"]),
        "t_injection_host_ns": (rx or {}).get("t_mono_ns"),
        "t_new_START_host_ns": (start or {}).get("t_mono_ns"),
        "escalated_to_a_bite": f["escalated_to_a_bite"],
    }


def check_crash(f: Record, old_pid: int | None) -> tuple[dict[str, bool], Record]:
    d, s, reg, rec = f["detect"], f["start"], f["registered"], f["recovered"]
    to_start = secs(guest_ms(d, s))
    checks = {
        "kicker_CTL_DIED_tier_1": bool(d) and d.get("tier") == 1,
        "new_START_with_a_new_pid": bool(s) and s.get("pid") not in (None, old_pid),
        "new_START_within_2_s_of_CTL_DIED_guest": to_start is not None and to_start <= RESTART_WITHIN_S,
        "HAM_SETUP_ok_conditions_added_or_exists": ham_ok(f["ham_setup"]),
        "kicker_CTL_REGISTERED_with_the_new_pid": bool(reg) and bool(s) and reg.get("pid") == s.get("pid"),
        "kicker_RECOVERED": bool(rec),
        "no_QMP_WATCHDOG": not f["watchdog"],
    }
    return checks, {"CTL_DIED_to_START_s_guest": to_start, "new_pid": (s or {}).get("pid"), "old_pid": old_pid}


def check_hang(f: Record, old_pid: int | None) -> tuple[dict[str, bool], Record]:
    h, sset, kill, s, rec = f["detect"], f["safe_set"], f["kill"], f["start"], f["recovered"]
    clr, safe, back = f["safe_cleared"], f["esc_safe"], f["esc_back"]
    to_start = secs(guest_ms(kill, s))
    back_ms = host_ms(clr, back)
    checks = {
        "FAULT_HANG_id_tier_2": bool(f["own"]) and f["own"].get("tier") == 2,
        "kicker_HANG_tier_2_beat_age_at_least_300_ms": bool(h) and h.get("tier") == 2
                                                        and (h.get("beat_age_ms") or 0) >= BEAT_TIMEOUT_MS,
        "SAFE_REQ_SET_ok": bool(sset) and sset.get("ok") is True,
        "CTL_KILL_REQ_ok": bool(kill) and kill.get("ok") is True,
        # KH-01a (Maher, after the rehearsals): either reason passes; the winning reason is reported for each hang
        "ESC_SAFE_reason_guest_safe_state_req_or_esc_cmd_stale":
            bool(safe) and safe.get("reason") in ("guest_safe_state_req", "esc_cmd_stale"),
        "new_START_with_a_new_pid": bool(s) and s.get("pid") not in (None, old_pid),
        "new_START_within_2_s_of_the_kill_guest": to_start is not None and to_start <= RESTART_WITHIN_S,
        "kicker_RECOVERED": bool(rec),
        "SAFE_REQ_CLEARED_ok": bool(clr) and clr.get("ok") is True,
        "ESC_back_in_GUEST_by_handback_in_air_or_rearmed_fresh_cmds":
            bool(back) and back.get("reason") in ("handback_in_air", "rearmed_fresh_cmds"),
        "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host": back_ms is not None and 0 <= back_ms <= BACK_IN_GUEST_WITHIN_MS,
        "no_QMP_WATCHDOG": not f["watchdog"],
    }
    return checks, {"kill_to_START_s_guest": to_start, "SAFE_REQ_CLEARED_to_ESC_GUEST_ms_host": back_ms,
                    "ESC_first_SAFE_reason": (safe or {}).get("reason"), "beat_age_ms": (h or {}).get("beat_age_ms")}


def check_overrun(f: Record, old_pid: int | None) -> tuple[dict[str, bool], Record]:
    o, kill, s, rec = f["detect"], f["kill"], f["start"], f["recovered"]
    to_start = secs(guest_ms(kill, s))
    checks = {
        "kicker_OVERRUN_tier_2": bool(o) and o.get("tier") == 2,
        "CTL_KILL_REQ_ok": bool(kill) and kill.get("ok") is True,
        "new_START_with_a_new_pid": bool(s) and s.get("pid") not in (None, old_pid),
        "kicker_RECOVERED": bool(rec),
        "no_QMP_WATCHDOG": not f["watchdog"],
    }
    return checks, {"kill_to_START_s_guest": to_start, "cpu_permille_at_OVERRUN": (o or {}).get("cpu_permille")}


def check_withheld(window: list[Record], rx4: Record) -> tuple[dict[str, bool], Record]:
    """Step 6 after the fourth crash: the records from the fourth FAULT_RX on."""
    tail = after(window, rx4) if rx4 else []
    w = first(evs(tail, "kicker", "KICKS_WITHHELD"))
    wd = first(evs(tail, "qmp", "WATCHDOG"))
    rst = first(evs(after(tail, wd), "qmp", "RESET")) if wd else {}
    safe = first([m for m in esc_modes(tail) if m.get("to") == "SAFE"])
    esc_ms = host_ms(w, safe)
    # guest stamp of KICKS_WITHHELD (converted to the host clock through tether_sync) to the host read time of WATCHDOG
    to_bite_sync = ms(w.get("t_guest_host_ns"), wd.get("t_mono_ns")) if w and wd else None
    to_bite_read = host_ms(w, wd)
    checks = {
        "kicker_KICKS_WITHHELD_reason_too_many_recoveries_tier_3":
            bool(w) and w.get("reason") == "too_many_recoveries" and w.get("tier") == 3,
        "ESC_SAFE_within_300_ms_of_KICKS_WITHHELD_host": esc_ms is not None and abs(esc_ms) <= ESC_AFTER_WITHHELD_MS,
        "QMP_WATCHDOG_0_8_to_1_5_s_after_KICKS_WITHHELD_guest_to_host_via_sync":
            to_bite_sync is not None and BITE_WINDOW_MS[0] <= to_bite_sync <= BITE_WINDOW_MS[1],
        "QMP_RESET_after_the_WATCHDOG": bool(rst),
    }
    return checks, {"KICKS_WITHHELD_to_QMP_WATCHDOG_ms_guest_to_host_via_sync": to_bite_sync,
                    "KICKS_WITHHELD_to_QMP_WATCHDOG_ms_host_read_times": to_bite_read,
                    "KICKS_WITHHELD_to_ESC_SAFE_ms_host_read_times": esc_ms,
                    "ESC_SAFE_reason": (safe or {}).get("reason"),
                    "WATCHDOG_to_RESET_ms_host": host_ms(wd, rst), "recoveries_in_window": (w or {}).get("recoveries")}


def check_kicker_death(window: list[Record], t_cmd_ns: int, stats_at_cmd: Record) -> tuple[dict[str, bool], Record]:
    """Step 9: the records from just before the slay command on."""
    wd = first(evs(window, "qmp", "WATCHDOG"))
    wd_ms = ms(t_cmd_ns, wd.get("t_mono_ns")) if wd else None
    before_bite = window[:pos(window, wd)] if wd else window
    lost = first(evs(before_bite, "flightctl", "KICKER_LOST"))
    modes_before = esc_modes(before_bite)
    stats = [r for r in before_bite if r.get("event") == "STATS" and r.get("t_mono_ns", 0) > t_cmd_ns]
    fresh0 = stats_at_cmd.get("fresh_cmds")
    fresh1 = stats[-1].get("fresh_cmds") if stats else None
    after_wd = after(window, wd) if wd else []
    safe = first([m for m in esc_modes(after_wd) if m.get("to") == "SAFE"])
    safe_ms = host_ms(wd, safe)
    rst = first([r for r in after_wd if r.get("src") == "qmp" and r.get("event") == "RESET"])
    back = [m for m in esc_modes(after_wd) if m.get("to") == "GUEST" and m.get("reason") == "handback_in_air"]
    checks = {
        "flightctl_KICKER_LOST": bool(lost),
        "commands_still_fresh_at_the_host_until_the_bite": fresh0 is not None and fresh1 is not None and fresh1 - fresh0 >= 100,
        "ESC_stays_GUEST_until_the_QMP_event": not modes_before,
        "QMP_WATCHDOG_0_8_to_1_5_s_after_the_kill_command_host": wd_ms is not None and BITE_WINDOW_MS[0] <= wd_ms <= BITE_WINDOW_MS[1],
        "ESC_SAFE_reason_qmp_watchdog": bool(safe) and safe.get("reason") == "qmp_watchdog",
        "ESC_SAFE_within_300_ms_of_the_QMP_event_host": safe_ms is not None and 0 <= safe_ms <= ESC_AFTER_WITHHELD_MS,
        "no_hand_back_in_the_air": not back,
        "QMP_RESET_after_the_WATCHDOG": bool(rst),
    }
    return checks, {"kill_command_to_QMP_WATCHDOG_ms_host": wd_ms, "QMP_WATCHDOG_to_ESC_SAFE_ms_host": safe_ms,
                    "fresh_cmds_at_the_kill_command": fresh0, "fresh_cmds_at_the_last_STATS_before_the_bite": fresh1,
                    "esc_modes_between_the_kill_and_the_bite": [m.get("to") for m in modes_before],
                    "ESC_SAFE_reason": (safe or {}).get("reason")}


def tier2_escalations(faults: list[Record]) -> Record:
    t2 = [f for f in faults if f["step"] in ("4", "5", "8")]
    bit = [f["fault_id"] for f in t2 if f["escalated_to_a_bite"]]
    return {"tier_2_faults": len(t2), "escalated_to_a_bite": len(bit), "fault_ids": bit, "target": 0}


# ---- per-step trace (post-processing) ----
def command_gaps(cols: dict[str, list[int]], fault_windows: list[tuple[int, int]],
                 bite_windows: list[tuple[int, int]]) -> list[Record]:
    """Gaps of 5 host steps or more between fresh commands, labelled (PAUSE-01). Windows are host ns ranges."""
    fresh = [i for i, v in enumerate(cols["fresh"]) if v]
    t = cols["t_host_start_ns"]
    out: list[Record] = []
    for a, b in zip(fresh, fresh[1:]):
        if b - a < LONG_GAP_STEPS:
            continue
        t0, t1 = t[a], t[b]
        label = "guest_pause"
        if any(t0 < hi and t1 > lo for lo, hi in bite_windows):
            label = "bite_reboot"
        elif any(t0 < hi and t1 > lo for lo, hi in fault_windows):
            label = "fault_gap"
        ga, gb = cols["guest_mono_ns"][a], cols["guest_mono_ns"][b]
        out.append({"label": label, "gap_steps": b - a, "gap_ms_host": round((t1 - t0) / 1e6, 3),
                    "t_host_ns_of_the_last_command_before": t0, "t_host_ns_of_the_next_command": t1,
                    "guest_clock_ns_of_the_last_command_before": ga if ga >= 0 else None,
                    "guest_clock_ns_of_the_next_command": gb if gb >= 0 else None,
                    "guest_gap_ms_guest_clock": round((gb - ga) / 1e6, 3) if ga >= 0 and gb >= 0 else None})
    return out


def host_step_stalls(cols: dict[str, list[int]]) -> list[Record]:
    """Host clock: a gap of more than 100 ms between two host steps (the whole VM or the simulator stopped)."""
    t = cols["t_host_start_ns"]
    return [{"source": "step_trace_host_step_gap", "clock": "host", "t_host_ns": t[i], "gap_ms": round((t[i + 1] - t[i]) / 1e6, 1)}
            for i in range(len(t) - 1) if t[i + 1] - t[i] > STALL_MS * 1e6]


def first_fresh_at_or_after(cols: dict[str, list[int]], t_ns: int) -> int | None:
    """Host time of the first host step at or after t_ns that accepted a fresh command."""
    t = cols["t_host_start_ns"]
    i = bisect.bisect_left(t, t_ns)
    while i < len(t):
        if cols["fresh"][i]:
            return t[i]
        i += 1
    return None


# ---------------------------------------------------------------------------------------------------------
# Host side
# ---------------------------------------------------------------------------------------------------------
class KhSim(fcq.Sim):
    """host/sim/sim_bridge.py with the QMP socket and the per-step trace, one for the whole run."""

    def __init__(self, name: str, seconds: float, shm: str, raw_dir: Path, qmp_path: str) -> None:
        base = raw_dir / f"kh-{name}"
        self.name = name
        self.log_path = Path(f"{base}-log.jsonl")
        self.json_path = Path(f"{base}-summary.json")
        self.traj_path = Path(f"{base}-traj.jsonl")
        self.out_path = Path(f"{base}-sim-output.txt")
        self.step_trace_path = Path(f"{base}-steps.bin")
        for p in (self.log_path, self.json_path, self.traj_path, self.out_path, self.step_trace_path):
            p.unlink(missing_ok=True)
        self.args = ["--shm", shm, "--seconds", str(seconds), "--publish-every", "2", "--pace", "realtime",
                     "--qmp", f"unix:{qmp_path}", "--log", str(self.log_path), "--json", str(self.json_path),
                     "--record-traj", str(self.traj_path), "--record-traj-ms", "20",
                     "--step-trace", str(self.step_trace_path)]
        self._records: list[Record] = []
        self._pos, self._partial = 0, b""
        with self.out_path.open("w") as out:
            self.proc = subprocess.Popen([sys.executable, str(fcq.SIM_SCRIPT), *self.args], cwd=REPO, stdout=out,
                                         stderr=subprocess.STDOUT,
                                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def wait_ev(self, src: str, event: str, timeout: float, after_index: int = 0, **match: Any) -> Record:
        return self.wait(lambda r: r.get("src") == src and r.get("event") == event
                         and all(r.get(k) == v for k, v in match.items()), timeout, after_index)

    def wait_esc_guest(self, timeout: float, after_index: int = 0) -> Record:
        return self.wait(lambda r: r.get("src") == "esc" and r.get("event") == "MODE" and r.get("to") == "GUEST",
                         timeout, after_index)


class Kh(Run):
    def __init__(self, console: TimedConsole, boot_timeout: float, shm: str, raw_dir: Path, qmp_path: str) -> None:
        super().__init__(console, None, boot_timeout)  # type: ignore[arg-type]  # no QMP client of its own
        self.shm, self.raw_dir, self.qmp_path = shm, raw_dir, qmp_path
        self.sim: KhSim | None = None
        self.faults: list[Record] = []
        self.guest: dict[str, Any] = {}
        self.instances: dict[str, Record] = {}
        self.restart_pids: dict[str, int | None] = {}
        self.bites: list[Record] = []

    def step(self, n: str, checks: dict[str, bool], keys: list[str], outputs: dict[str, Any], **extra: Any) -> bool:
        return self.record(n, STEP_TITLES[n], checks, keys, outputs, **extra)

    # ---- guest ----
    def wait_boot(self, mark: int) -> bool:
        c = self.console
        if c.wait_for(r"Startup complete", mark, self.boot_timeout) is None:
            return False
        c.send("\n")
        time.sleep(1.0)
        self.sh("cd /system/bin")
        return True

    def bring_up(self, boot: str, kicker_extra: str = "") -> Record:
        """wdt-i6300esb, devp-ivshmem, ham and the kicker, in this order (the controller comes later)."""
        c = self.console
        mark = c.size()
        self.sh(f"./wdt-i6300esb -v -u {K_UID} -g {K_GID} &")
        c.wait_for(r'"src":"wdt-i6300esb","event":"boot_cause"[^\n]*\}', mark, 15.0)
        self.sh(f"./devp-ivshmem -v -g {SHARED_GID} &")
        c.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.3)
        self.sh("./ham &")
        time.sleep(1.0)
        extra = f" {kicker_extra}" if kicker_extra else ""
        command = f"./kicker -u {K_UID} -g {SHARED_GID} -c {F_UID}{extra} > /tmp/kicker-{boot}.out 2>&1 &"
        self.sh(command)
        time.sleep(0.5)
        devices = self.sh("ls -l /dev/wdt0 /dev/tether0")[0]
        text = c.text(mark)
        info = {"kicker_command": command, "console": text, "devices": devices,
                "wdt_boot_cause": last_event(text, "wdt-i6300esb", "boot_cause")}
        self.instances[f"setup-{boot}"] = info
        return info

    def start_fc(self, tag: str, args: str = "") -> int:
        extra = f" {args}" if args else ""
        command = (f'(./flightctl -H -u {F_UID} -g {F_GID}{extra} -v 2>/tmp/fc-{tag}.err; '
                   f"echo FC-{tag}-EXIT=$?) &")
        self.instances[f"flightctl-{tag}"] = {"command": command}
        assert self.sim is not None
        mark = self.sim.mark()
        self.sh(command)
        return mark

    def inject(self, kind: str, fid: int, a: int | None = None, b: int | None = None,
               retry_s: float = 0.0) -> tuple[Record, list[Record], str]:
        command = f"./seu-inject once -f {kind} -i {fid}"
        command += "" if a is None else f" -a {a}"
        command += "" if b is None else f" -b {b}"
        attempts: list[Record] = []
        text = ""
        end = time.monotonic() + retry_s
        while True:
            t = time.monotonic_ns()
            out, status = self.sh(command)
            res = last_event(out, "seu-inject", "FAULT_SENT")
            attempts.append({"t_command_sent_host_ns": t, "result": res, "exit_status": status})
            text += f"$ {command}\n{out}\n[exit status {status}]\n"
            if res.get("ok") is True or time.monotonic() >= end:
                return res, attempts, text
            time.sleep(0.1)

    # ---- simulator ----
    def new_sim(self) -> KhSim:
        self.sim = KhSim("run", 3000.0, self.shm, self.raw_dir, self.qmp_path)
        if not self.sim.wait(lambda r: r.get("event") == "STATS", 60.0):
            raise RuntimeError("the simulator did not start")
        return self.sim

    def wait_guest_mode(self, timeout: float) -> bool:
        """Wait until a STATS record read from now on says the ESC is in GUEST."""
        assert self.sim is not None
        return bool(self.sim.wait(lambda x: x.get("event") == "STATS" and x.get("mode") == "GUEST", timeout,
                                  self.sim.mark()))

    def pid_of(self, name: str) -> list[int]:
        out, _ = self.sh("pidin arg")
        return fcq.pids_of(out, name)

    def alive(self) -> bool:
        """A step may go on only while kicker, ham and flightctl are all running (the system is not half dead)."""
        try:
            return all(self.pid_of(n) for n in ("kicker", "flightctl", "ham"))
        except Exception:  # noqa: BLE001
            return False

    def current_fc_pid(self) -> int | None:
        assert self.sim is not None
        starts = evs(self.sim.records(), "flightctl", "START")
        return starts[-1].get("pid") if starts else None

    def window_records(self, mark: int, thin: bool = True) -> list[Record]:
        assert self.sim is not None
        rows = self.sim.records()[mark:]
        return [r for r in rows if r.get("event") not in ("STATS", "FEATURES")] if thin else rows

    def fault_step(self, step: str, kind: str, fid: int, a: int | None = None, b: int | None = None,
                   settle_s: float = 0.7) -> tuple[Record, Record, list[Record], str]:
        """Inject one fault, wait for the kicker to recover it, and return (follow, injection result, window, text)."""
        assert self.sim is not None
        old_pid = self.current_fc_pid()
        mark = self.sim.mark()
        result, attempts, text = self.inject(kind, fid, a, b)
        sim = self.sim
        rec = sim.wait_ev("kicker", "RECOVERED", FOLLOW_S, mark)
        if rec:  # then until the ESC is in GUEST again (the next STATS record that says so), at most 8 s
            i = pos(sim.records(), rec)
            sim.wait(lambda x: x.get("event") == "STATS" and x.get("mode") == "GUEST", 8.0,
                     (i if i is not None else mark) + 1)
        time.sleep(settle_s)
        window = sim.records()[mark:]
        f = follow(window, fid, kind)
        self.faults.append({"step": step, "old_pid": old_pid, "injection": result, "attempts": attempts, **f_summary(f)})
        self.faults[-1]["_f"] = f
        return f, result, [r for r in window if r.get("event") not in ("STATS", "FEATURES")], text

    # ---- results ----
    def thin_window(self, mark: int) -> list[str]:
        return [json.dumps(r, separators=(",", ":")) for r in self.window_records(mark)]


def f_summary(f: Record) -> Record:
    info = fault_info(f)
    return {k: v for k, v in info.items()}


def interesting(rows: list[Record], *srcs: str) -> list[Record]:
    return [r for r in rows if r.get("src") in srcs]


# ---------------------------------------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------------------------------------
class Abort(Exception):
    pass


def step1(r: Kh) -> bool:
    sim = r.new_sim()
    r.guest["files"] = r.sh("ls -l /system/lib/libham.so.2 ham hamctrl slay kicker flightctl seu-inject wdtctl")[0]
    r.guest["id"] = r.sh("id")[0]
    setup = r.bring_up("1")
    mark = sim.mark()
    r.start_fc("1")
    start = sim.wait_ev("flightctl", "START", 30.0, mark)
    guest_mark = mark
    arm = sim.wait_esc_guest(30.0, mark)
    time.sleep(0.5)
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
        "HAM_SETUP_death_restart_hb_kill_all_added": all(ham.get(k) == "added" for k in HAM_CONDITIONS),
        "flightctl_KICKER_CONNECTED_hello_true": conn.get("hello") is True,
        "kicker_CTL_REGISTERED_with_flightctls_pid": bool(reg) and bool(start) and reg.get("pid") == start.get("pid"),
        "kicker_WDT_ARMED_ok_armed_1": armed.get("ok") is True and armed.get("armed") == 1,
        "ESC_reaches_GUEST": bool(arm),
    }
    keys = [json.dumps(x, separators=(",", ":")) for x in (boot, lp, ham, conn, start, reg, armed, arm) if x]
    ok = r.step("1", checks, keys, {"setup_console": setup["console"], "ls": r.guest["files"],
                                    "devices": setup["devices"], "host_log_records": [x for x in ring if x.get("event") != "STATS"]},
                esc_GUEST_after_START_ms_host=host_ms(start, arm), wdt_boot_cause_from_the_driver=setup["wdt_boot_cause"])
    return ok


def step2(r: Kh) -> bool:
    assert r.sim is not None
    sim = r.sim
    mark = sim.mark()
    before = sim.stats()
    time.sleep(20.0)
    after_stats = sim.stats()
    rows = sim.records()[mark:]
    bad = [x for x in rows if x.get("src") == "kicker" and x.get("event") in ("HANG", "OVERRUN", "CTL_DIED", "KICKS_WITHHELD")]
    wd = evs(rows, "qmp", "WATCHDOG")
    checks = {
        "no_kicker_HANG_OVERRUN_CTL_DIED_KICKS_WITHHELD": not bad,
        "no_QMP_WATCHDOG": not wd,
        "ESC_safe_entries_0": after_stats.get("safe_entries") == 0 and after_stats.get("mode") == "GUEST",
    }
    return r.step("2", checks, [f"safe_entries {after_stats.get('safe_entries')}, mode {after_stats.get('mode')}, "
                                f"fresh_cmds {before.get('fresh_cmds')} -> {after_stats.get('fresh_cmds')}"],
                  {"unexpected_records": bad + wd}, stats_before=before, stats_after=after_stats)


def run_fault_step(r: Kh, step: str, kind: str, ids: list[int], checker: Any, a: int | None = None,
                   b: int | None = None) -> bool:
    """Steps 3, 4 and 5: the same fault again and again, 5 s apart; every fault gets its own checks."""
    assert r.sim is not None
    all_checks: dict[str, bool] = {}
    keys: list[str] = []
    outputs: dict[str, Any] = {}
    per_fault: list[Record] = []
    t_prev: int | None = None
    for i, fid in enumerate(ids):
        if t_prev is not None:
            fcq.sleep_until(t_prev + 5_000_000_000)  # faults 5 s apart (from the previous injection)
        if not r.alive():
            all_checks[f"fault_{i + 1}_the_system_is_alive_before_the_injection"] = False
            break
        f, result, rows, text = r.fault_step(step, kind, fid, a, b)
        t_prev = (f["rx"] or {}).get("t_mono_ns") or time.monotonic_ns()
        checks, info = checker(f, r.faults[-1]["old_pid"])
        all_checks[f"fault_{i + 1}_injection_ok_true"] = result.get("ok") is True
        for k, v in checks.items():
            all_checks[f"fault_{i + 1}_{k}"] = bool(v)
        outputs[f"fault_{i + 1}_seu_inject"] = text
        outputs[f"fault_{i + 1}_host_log_records"] = rows
        keys += [json.dumps(x, separators=(",", ":")) for x in (f["rx"], f["detect"], f["kill"], f["start"], f["recovered"]) if x]
        per_fault.append({"fault_id": fid, **info})
    return r.step(step, all_checks, keys, outputs, faults=per_fault)


def step6(r: Kh) -> bool:
    """Four crashes 1 s apart: the kicker withholds its kicks, the watchdog bites, the VM resets."""
    assert r.sim is not None
    sim, c = r.sim, r.console
    ids = [61, 62, 63, 64]
    if not r.alive():
        return r.step("6", {"the_system_is_alive_before_the_injections": False}, [], {})
    # steps 3 to 5 leave the ESC in GUEST; wait for it so that the SAFE of this step is this step's own
    r.wait_guest_mode(15.0)
    # The kicker's limit counts recoveries in the last 10 s. Steps 3 to 5 end with a recovery, so start this step only
    # when the last one is more than 10 s old (plus a margin); then the limit is reached by the 4th crash of this
    # step and by nothing else (a scheduling detail of the runner, not a pass rule).
    last_rec = max((x.get("t_mono_ns", 0) for x in evs(sim.records(), "kicker", "RECOVERED")), default=0)
    fcq.sleep_until(last_rec + int(CLEAN_WINDOW_S * 1e9))
    time.sleep(0.5)
    mark = sim.mark()
    console_mark = c.size()
    t_first = time.monotonic_ns()
    attempts_all: list[Record] = []
    texts: list[str] = []
    for i, fid in enumerate(ids):
        fcq.sleep_until(t_first + i * 1_000_000_000)
        old_pid = r.current_fc_pid()
        res, attempts, text = r.inject("crash", fid, retry_s=1.5)
        attempts_all.append({"fault_id": fid, "old_pid": old_pid, "attempts": attempts, "result": res})
        texts.append(text)
    window = sim.records()[mark:]
    rx4 = first(evs(window, "flightctl", "FAULT_RX", fault_id=ids[-1]))
    sim.wait_ev("kicker", "KICKS_WITHHELD", 8.0, mark)
    wd = sim.wait_ev("qmp", "WATCHDOG", 6.0, mark)
    rst = sim.wait_ev("qmp", "RESET", 6.0, mark)
    t_bite = time.monotonic_ns()
    flags_at_the_bite = peek_flags(r.shm)
    up = bool(rst) and r.wait_boot(console_mark)
    time.sleep(0.3)
    flags_after_the_reboot = peek_flags(r.shm)
    window = sim.records()[mark:]
    checks, info = check_withheld(window, rx4)
    checks.update({f"crash_{k + 1}_injected_ok_true": a["result"].get("ok") is True for k, a in enumerate(attempts_all)})
    checks["the_guest_booted_again_after_the_reset"] = up
    per = []
    for fid in ids[:3]:  # the first three are ordinary recoveries; reported like step 3's
        f = follow(window, fid, "crash")
        per.append(fault_info(f))
    r.bites.append({"step": "6", "t_watchdog_host_ns": (wd or {}).get("t_mono_ns"), "t_reset_host_ns": (rst or {}).get("t_mono_ns"),
                    "booted_again": up})
    keys = [json.dumps(x, separators=(",", ":")) for x in (first(evs(window, "kicker", "KICKS_WITHHELD")), wd, rst) if x]
    return r.step("6", checks, keys,
                  {"seu_inject": "\n".join(texts), "host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")],
                   "console_before_the_reset": c.text(console_mark).split("SeaBIOS")[0][-6000:]},
                  measured=info, injections=attempts_all, crashes_1_to_3=per, host_s_to_boot=round((time.monotonic_ns() - t_bite) / 1e9, 1),
                  guest_flags_word_in_shm={"at_the_bite": flags_at_the_bite, "after_the_reboot": flags_after_the_reboot,
                                           "note": "read-only peek, bit 0 = safe_state_req; shm is host-owned and survives the VM reset"})


def step7(r: Kh) -> bool:
    assert r.sim is not None
    sim = r.sim
    mark_ring = sim.mark()
    flags_before = peek_flags(r.shm)
    setup = r.bring_up("2", "-b 10000")
    mark = r.start_fc("2")
    start = sim.wait_ev("flightctl", "START", 30.0, mark)
    arm = sim.wait_esc_guest(120.0, mark)
    time.sleep(0.5)
    flags_after = peek_flags(r.shm)
    rows = sim.records()[mark_ring:]
    boot = first(evs(rows, "kicker", "BOOT_CAUSE"))
    lp = first(evs(rows, "kicker", "LEAST_PRIV"))
    ham = first(evs(rows, "flightctl", "HAM_SETUP"))
    armed = first(evs(rows, "kicker", "WDT_ARMED"))
    ks = first(evs(rows, "kicker", "KICKER_START"))
    out_user, rc_user = r.sh(f"on -u {F_UID}:{F_GID} /system/bin/wdtctl open-test")
    op = last_event(out_user, "wdtctl", "open")
    checks = {
        "kicker_started_with_b_10000": ks.get("beat_ms") == 10000,
        "kicker_BOOT_CAUSE_WATCHDOG": boot.get("cause") == "WATCHDOG",
        "kicker_LEAST_PRIV_ok_io_errno_1": lp.get("ok") is True and lp.get("io_errno") == 1,
        "flightctl_HAM_SETUP_ok": ham.get("ok") is True,
        "kicker_WDT_ARMED_ok": armed.get("ok") is True and armed.get("armed") == 1,
        "ESC_back_to_GUEST": bool(arm),
        "as_F_open_wdt0_fails_with_EACCES": op.get("ok") == 0 and op.get("errno_name") == "EACCES",
    }
    init = first(evs(rows, "kicker", "SAFE_REQ_INIT"))  # reported, not a pass rule (KH-01 decision B)
    keys = [json.dumps(x, separators=(",", ":")) for x in (boot, init, lp, ham, armed, start, arm) if x] + key_lines(out_user, '"event":"open"')
    return r.step("7", checks, keys, {"setup_console": setup["console"], "open_as_F": out_user,
                                      "host_log_records": [x for x in rows if x.get("event") not in ("STATS", "FEATURES")]},
                  esc_reason=(arm or {}).get("reason"), esc_GUEST_after_START_ms_host=host_ms(start, arm),
                  wdt_boot_cause_from_the_driver=setup["wdt_boot_cause"], open_as_F_exit_status=rc_user,
                  guest_flags_word_in_shm={"before_the_kicker_started": flags_before, "after_the_ESC_wait": flags_after,
                                           "note": "read-only peek, bit 0 = safe_state_req"})


def step8(r: Kh) -> bool:
    assert r.sim is not None
    sim, c = r.sim, r.console
    if not r.alive():
        return r.step("8", {"the_system_is_alive_before_the_injection": False}, [], {})
    old_pid = r.current_fc_pid()
    console_mark = c.size()
    mark = sim.mark()
    result, attempts, text = r.inject("hang", 80)
    hang = sim.wait_ev("flightctl", "FAULT_HANG", 5.0, mark, fault_id=80)
    start = sim.wait(lambda x: x.get("src") == "flightctl" and x.get("event") == "START" and x.get("pid") != old_pid,
                     HAM_RESTART_WITHIN_S + 10.0, mark)
    sim.wait_ev("kicker", "RECOVERED", 10.0, mark)
    time.sleep(1.0)
    window = sim.records()[mark:]
    f = follow(window, 80, "hang")
    died = first(evs(after(window, f["rx"]) if f["rx"] else [], "kicker", "CTL_DIED"))
    f["detect"] = died  # the kicker sees a death, not a hang
    rec = f["recovered"]
    to_start = secs(guest_ms(hang, start))
    checks = {
        "injection_ok_true": result.get("ok") is True,
        "FAULT_HANG_id_80_tier_2": bool(hang) and hang.get("tier") == 2,
        "flightctl_restarted_within_5_s_of_the_hang_guest": bool(start) and start.get("pid") != old_pid and to_start is not None and to_start <= HAM_RESTART_WITHIN_S,
        "kicker_CTL_DIED_then_RECOVERED": bool(died) and bool(rec) and pos(window, died) is not None and pos(window, rec) is not None
                                          and pos(window, died) < pos(window, rec),
        "not_the_kicker_no_HANG_OVERRUN_CTL_KILL_REQ": not (evs(window, "kicker", "HANG") or evs(window, "kicker", "OVERRUN")
                                                              or evs(window, "kicker", "CTL_KILL_REQ")),
        "no_QMP_WATCHDOG": not f["watchdog"],
    }
    info = fault_info(f)
    info["restart_time_anchor_to_new_START_ms_guest"] = guest_ms(died, start)
    info["injection_to_new_START_ms_guest"] = guest_ms(hang, start)
    r.faults.append({"step": "8", "old_pid": old_pid, "injection": result, "attempts": attempts, **info, "_f": f})
    ham_lines = [ln.strip() for ln in c.text(console_mark).splitlines() if re.search(r"hb_missed|kill|ham", ln, re.I)][:20]
    keys = [json.dumps(x, separators=(",", ":")) for x in (hang, died, start, rec) if x]
    return r.step("8", checks, keys, {"seu_inject": text, "console_lines_about_ham": ham_lines,
                                      "host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")]},
                  measured={"FAULT_HANG_to_new_START_s_guest": to_start, **info})


def step9(r: Kh) -> bool:
    """Kicker death (KD-01): as root `slay -s KILL kicker`; no restart of the kicker, ever."""
    assert r.sim is not None
    sim, c = r.sim, r.console
    if not r.alive():
        return r.step("9", {"the_system_is_alive_before_the_kill": False}, [], {})
    r.wait_guest_mode(30.0)
    time.sleep(3.0)
    stats_before = sim.stats()
    flags_before_kill = peek_flags(r.shm)
    mark = sim.mark()
    console_mark = c.size()
    t_cmd = time.monotonic_ns()
    out, status = r.sh(f"{SLAY} -s KILL kicker")
    wd = sim.wait_ev("qmp", "WATCHDOG", 6.0, mark)
    rst = sim.wait_ev("qmp", "RESET", 6.0, mark)
    up = bool(rst) and r.wait_boot(console_mark)
    time.sleep(0.5)
    window = sim.records()[mark:]
    checks, info = check_kicker_death(window, t_cmd, stats_before)
    r.bites.append({"step": "9", "t_watchdog_host_ns": (wd or {}).get("t_mono_ns"), "t_reset_host_ns": (rst or {}).get("t_mono_ns"),
                    "booted_again": up})
    # boot 3: the kicker alone, to read its BOOT_CAUSE after the second bite (it is never given a controller)
    mark3 = sim.mark()
    setup = r.bring_up("3", "-b 10000") if up else {"console": "", "wdt_boot_cause": {}}
    time.sleep(0.5)
    rows3 = sim.records()[mark3:]
    boot = first(evs(rows3, "kicker", "BOOT_CAUSE"))
    checks["the_guest_booted_again_after_the_reset"] = up
    checks["after_the_reboot_kicker_BOOT_CAUSE_WATCHDOG"] = boot.get("cause") == "WATCHDOG"
    keys = [json.dumps(x, separators=(",", ":")) for x in (first(evs(window, "flightctl", "KICKER_LOST")), wd, rst, boot) if x]
    return r.step("9", checks, keys, {"slay_output": out, "host_log_records": [x for x in window if x.get("event") not in ("STATS", "FEATURES")],
                                      "boot_3_setup_console": setup["console"], "boot_3_host_log_records": [x for x in rows3 if x.get("event") not in ("STATS", "FEATURES")]},
                  measured=info, slay_exit_status=status, t_kill_command_host_ns=t_cmd,
                  guest_flags_word_in_shm_before_the_kill=flags_before_kill,
                  wdt_boot_cause_from_the_driver_boot_3=setup["wdt_boot_cause"])


# ---------------------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------------------
def execute(args: argparse.Namespace, raw_dir: Path) -> Record:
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
    fresh = REPO / "build" / "image-kh"
    fcq.fresh_image(image, fresh)
    code = {"commit": git("rev-parse", "--short", "HEAD"),
            "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "apps", "drivers", "include", "tools", "scripts", "host"),
            **{"sha256_" + p.name: sha256(p) for p in (
                REPO / "apps" / "kicker" / "kicker", REPO / "apps" / "flightctl" / "flightctl",
                REPO / "apps" / "seu-inject" / "seu-inject", REPO / "drivers" / "devp-ivshmem" / "devp-ivshmem",
                REPO / "drivers" / "wdt-i6300esb" / "wdt-i6300esb")},
            # the sources and the runner as they were run (the tree is committed after the run)
            **{"sha256_source_" + p.name: sha256(p) for p in (
                Path(__file__).resolve(), REPO / "apps" / "kicker" / "kicker_qnx.c",
                REPO / "apps" / "flightctl" / "flightctl_qnx.c")},
            "image_sha256": {n: sha256(image / "output" / n) for n in fcq.IMAGE_FILES}}
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M", TETHER_IMAGE_DIR=str(fresh))
    started_utc = dt.datetime.now(dt.timezone.utc)
    t0_wall, t0_mono = time.time(), time.monotonic()
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = TimedConsole(proc)
    r = Kh(console, args.boot_timeout, args.shm, raw_dir, args.qmp)

    aborted: str | None = None
    try:
        if console.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
            raise Abort("the guest did not finish its start-up")
        console.send("\n")
        time.sleep(1.0)
        r.guest["uname"] = r.sh("uname -a")[0]
        r.sh("cd /system/bin")
        run_all(r)
    except Abort as err:
        aborted = f"stopped: {err}"
        print(aborted)
    except Exception as err:  # noqa: BLE001  keep the evidence gathered so far, whatever went wrong
        aborted = "harness error: " + repr(err)
        print("aborted:", aborted)
        import traceback
        traceback.print_exc()
    finally:
        sim_out = finish_sim(r)
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / "kh-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
        for leftover in (args.shm, args.qmp):
            if os.path.exists(leftover):
                os.unlink(leftover)

    order = [str(n) for n in range(1, 10)]
    for n in order:
        if n not in r.steps:
            r.steps[n] = {"title": STEP_TITLES[n], "result": "not run", "why": aborted or "not reached"}
    qmp = [x for x in sim_out["records"] if x.get("src") == "qmp"]
    wd = [x for x in qmp if x["event"] == "WATCHDOG"]
    unexpected = [x for x in qmp if x["event"] not in ("WATCHDOG", "RESET", "DISCONNECTED")] \
        + ([] if len(wd) == len(r.bites) else [{"event": "number of WATCHDOG events differs from the bites the steps made",
                                               "watchdog_events": len(wd), "bites": len(r.bites)}])
    passed = sum(r.steps[n]["result"] == "pass" for n in order)
    faults = [{k: v for k, v in f.items() if k != "_f"} for f in r.faults]
    restart_guest = [f.get("restart_time_anchor_to_new_START_ms_guest") for f in r.faults if f["step"] in ("3", "4", "5")]
    restart_sync = [f.get("restart_time_anchor_to_new_START_ms_guest_to_host_via_sync") for f in r.faults if f["step"] in ("3", "4", "5")]
    restart_host = [f.get("restart_time_anchor_to_new_START_ms_host_read_times") for f in r.faults if f["step"] in ("3", "4", "5")]
    step8 = [f for f in faults if f["step"] == "8"]
    in35 = [f for f in faults if f["step"] in ("3", "4", "5")]
    rec_keys = ("restart_time_anchor_to_RECOVERED_ms_guest", "restart_time_anchor_to_RECOVERED_ms_guest_to_host_via_sync",
                "restart_time_anchor_to_RECOVERED_ms_host_read_times")
    to_recovered = {
        "steps_3_to_5": {k: spread([f.get(k) for f in in35]) for k in rec_keys},
        "step_8_HAM_backstop": {k: spread([f.get(k) for f in step8]) for k in rec_keys},
        "note": "CTL_DIED (crash) or CTL_KILL_REQ (hang, overrun) to the kicker's RECOVERED; the kicker leaves GRACE only "
                "after the new controller has 100 ms of healthy beats, so this is the number a grace window has to cover; "
                "the first key is the guest clock (both are kicker events), the other two are the sync and host-read-time views"}
    kicker_starts = [{"t_host_ns": x["t_mono_ns"], "grace_ms": x.get("grace_ms"), "beat_ms": x.get("beat_ms"),
                      "hold_ms": x.get("hold_ms")}
                     for x in sim_out["records"] if x.get("src") == "kicker" and x.get("event") == "KICKER_START"]
    withheld = [{"t_host_ns": x["t_mono_ns"], "reason": x.get("reason"), "trigger": x.get("trigger"),
                 "recoveries": x.get("recoveries")}
                for x in sim_out["records"] if x.get("src") == "kicker" and x.get("event") == "KICKS_WITHHELD"]
    result: Record = {
        "label": args.label, "qemu_version": qemu_version, "sdp_version": args.sdp_version, "mujoco_version": mujoco.__version__,
        "guest_uname": r.guest.get("uname", ""), "code": code,
        "transport": "ivshmem-plain, polling; host/sim/sim_bridge.py at 500 Hz (--publish-every 2), ESC staleness 300 ms, QMP",
        "pass_rules": "docs/decisions.md KH-01; how they are measured: module docstring of apps/kicker/test/run_kh_qemu.py",
        "users": {"kicker": f"{K_UID}:{SHARED_GID} (user id of K; /dev/wdt0 is {K_UID}:{K_GID} mode 0600)", "flightctl": f"{F_UID}:{F_GID}",
                  "tether0_group": SHARED_GID, "kicker_command": "kicker -u 1001 -g 1000 -c 1000 [-b 10000]",
                  "flightctl_command": f"flightctl -H -u {F_UID} -g {F_GID} -v"},
        "timing_note": "QEMU/KVM nested in WSL2; one run, comparisons only; 'host' = the simulator's/runner's monotonic clock, "
                       "'guest' = QNX CLOCK_MONOTONIC stamps, 'guest->host via sync' = tether_sync conversion; never mixed in one number",
        "run": {"started_utc": started_utc.isoformat(timespec="seconds"),
                "ended_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "wall_clock_s": round(time.time() - t0_wall, 1), "monotonic_s": round(time.monotonic() - t0_mono, 1)},
        "passed": f"{passed} of 9", "summary": {n: r.steps[n]["result"] for n in order}, "aborted": aborted,
        "reported_no_limit": {
            "restart_time_CTL_DIED_or_CTL_KILL_REQ_to_new_START_steps_3_to_5": {
                "guest_clock_ms": spread(restart_guest), "guest_to_host_via_sync_ms": spread(restart_sync),
                "host_read_times_ms": spread(restart_host),
                "note": "grace window (THRESH-02) = p99 + 129 ms; n is small, so p99 is the max"},
            "restart_time_CTL_DIED_or_CTL_KILL_REQ_to_RECOVERED": to_recovered,
            "step_4_winning_ESC_SAFE_reason_per_hang": [
                {"fault_id": f["fault_id"], "reason": f.get("esc_first_SAFE_reason"),
                 "ESC_SAFE_ahead_of_the_kicker_SAFE_REQ_SET_ms_host": f.get("ESC_SAFE_ahead_of_the_kicker_SAFE_REQ_SET_ms_host"),
                 "kicker_beat_age_ms_at_HANG_guest": f.get("beat_age_ms_at_HANG_guest")}
                for f in faults if f["step"] == "4"],
            "step_8_HAM_backstop": step8,
            "tier_2_faults_that_escalated_to_a_bite": tier2_escalations(faults),
            "kicker_START_parameters_per_start": kicker_starts,
            "KICKS_WITHHELD_events": withheld,
            "KICKS_WITHHELD_grace_expired_events": [w for w in withheld if w["reason"] == "grace_expired"]},
        "faults": faults,
        "vm_stalls_over_100_ms": sim_out["stalls"],
        "command_gaps_of_5_or_more_host_steps": sim_out["gaps"],
        "step_trace": sim_out["trace_info"],
        "steps": {n: r.steps[n] for n in order},
        "setup": {k: v for k, v in r.instances.items() if k.startswith("setup-")},
        "guest": {"files": r.guest.get("files", ""), "id": r.guest.get("id", "")},
        "bites": r.bites,
        "qmp_events_read_by_the_simulator": [{"event": x["event"], "t_host_ns": x["t_mono_ns"], "data": x.get("data")} for x in qmp],
        "unexpected_qmp_events": unexpected,
        "simulator": {"args": r.sim.args if r.sim else None, "exit_status": sim_out["exit_status"], "summary": sim_out["summary"],
                      "complete_host_log": fcq.rel(r.sim.log_path) if r.sim else None},
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    result["pass"] = aborted is None and not unexpected and passed == 9
    return result


def run_all(r: Kh) -> None:
    ok = step1(r)
    if not ok:
        raise Abort("step 1 failed: nothing else can run without a start-up")
    for n, fn in (("2", step2),
                  ("3", lambda k: run_fault_step(k, "3", "crash", [31, 32, 33], check_crash)),
                  ("4", lambda k: run_fault_step(k, "4", "hang", [41, 42, 43], check_hang)),
                  ("5", lambda k: run_fault_step(k, "5", "overrun", [51], check_overrun, 3000, 1500))):
        fn(r)
        if not r.alive():
            raise Abort(f"after step {n} a program is gone or the guest does not answer")
    if not step6(r) or not r.bites or not r.bites[-1]["booted_again"]:
        for n in ("7", "8", "9"):
            r.skip(n, STEP_TITLES[n], "step 6 did not end in a bite and a second boot")
        return
    step7(r)
    if not r.alive():
        for n in ("8", "9"):
            r.skip(n, STEP_TITLES[n], "step 7 left the system without kicker, HAM or flightctl")
        return
    step8(r)
    step9(r)


def finish_sim(r: Kh) -> Record:
    """Stop the simulator, read its log and trace, and make everything that needs the whole run."""
    out: Record = {"records": [], "stalls": [], "gaps": [], "trace_info": {}, "summary": {}, "exit_status": None}
    if r.sim is None:
        return out
    sim = r.sim
    sim.stop()
    records = sim.records()
    out["records"], out["exit_status"] = records, sim.proc.returncode
    if sim.json_path.exists():
        out["summary"] = json.loads(sim.json_path.read_text(encoding="utf-8"))
    stalls = [{"in": "simulator", **s} for s in fcq.find_stalls(records, [])]
    fault_windows: list[tuple[int, int]] = []
    bite_windows: list[tuple[int, int]] = []
    cols: dict[str, list[int]] | None = None
    if sim.step_trace_path.exists():
        meta, cols = amf.read_trace(sim.step_trace_path)
        out["trace_info"] = {"file": fcq.rel(sim.step_trace_path), "rows": meta["rows"], "columns": meta["columns"]}
        stalls += [{"in": "step trace", **s} for s in host_step_stalls(cols)]
    for f in r.faults:
        t0 = f.get("t_injection_host_ns")
        t1 = first_after = None
        if cols is not None and f.get("t_new_START_host_ns"):
            t1 = first_fresh_at_or_after(cols, f["t_new_START_host_ns"])
        f["first_fresh_command_at_the_host_after_the_new_START_t_host_ns"] = t1
        f["injection_to_first_fresh_command_after_the_new_START_ms_host"] = ms(t0, t1)
        if t0 is not None:
            end = t1 if t1 is not None else t0 + 15_000_000_000
            fault_windows.append((t0 - 50_000_000, end + 50_000_000))
    for b in r.bites:
        if b.get("t_watchdog_host_ns"):
            lo = b["t_watchdog_host_ns"]
            bite_windows.append((lo - 2_000_000_000, lo + 120_000_000_000))
    # steps 6 and 9: the crashes of step 6 and the kill of step 9 are faults too
    for x in records:
        if x.get("src") == "flightctl" and x.get("event") == "FAULT_RX" and x.get("fault_id") in (61, 62, 63, 64):
            fault_windows.append((x["t_mono_ns"] - 50_000_000, x["t_mono_ns"] + 3_000_000_000))
    if cols is not None:
        out["gaps"] = command_gaps(cols, fault_windows, bite_windows)
    out["stalls"] = stalls
    return out


def write_json(result: Record, out_path: Path) -> None:
    fcq.write_json(result, out_path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-kh.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-kh")
    ap.add_argument("--json", default=str(REPO / "results" / "kh-qemu.json"), help="result file (default results/kh-qemu.json)")
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="transcripts and logs (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)
    out_path = Path(args.json)
    if out_path.exists():
        print(f"{out_path.name} exists already; move it away or pass --json (a recorded run is not overwritten)")
        return 2
    import mujoco  # noqa: F401  fail before booting if this Python does not have it
    result = execute(args, Path(args.raw_dir))
    write_json(result, out_path)
    print("summary:", result["summary"])
    print("passed:", result["passed"], "| pass:", result["pass"], "| unexpected QMP events:", result["unexpected_qmp_events"])
    print("restart time (guest ms):", json.dumps({k: v for k, v in result["reported_no_limit"]["restart_time_CTL_DIED_or_CTL_KILL_REQ_to_new_START_steps_3_to_5"]["guest_clock_ms"].items() if k != "values"}))
    tr = result["reported_no_limit"]["restart_time_CTL_DIED_or_CTL_KILL_REQ_to_RECOVERED"]
    print("anchor -> RECOVERED (guest ms), steps 3-5:", json.dumps({k: v for k, v in tr["steps_3_to_5"]["restart_time_anchor_to_RECOVERED_ms_guest"].items() if k != "values"}))
    print("anchor -> RECOVERED (guest ms), step 8:", json.dumps({k: v for k, v in tr["step_8_HAM_backstop"]["restart_time_anchor_to_RECOVERED_ms_guest"].items() if k != "values"}))
    print("tier-2 escalations:", json.dumps(result["reported_no_limit"]["tier_2_faults_that_escalated_to_a_bite"]))
    print("kicker grace_ms per start:", [s["grace_ms"] for s in result["reported_no_limit"]["kicker_START_parameters_per_start"]],
          "| KICKS_WITHHELD reasons:", [w["reason"] for w in result["reported_no_limit"]["KICKS_WITHHELD_events"]])
    print("VM stalls over 100 ms:", json.dumps(result["vm_stalls_over_100_ms"]))
    print("long command gaps:", json.dumps([(g["label"], g["gap_steps"]) for g in result["command_gaps_of_5_or_more_host_steps"]]))
    print("wrote", fcq.rel(out_path))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
