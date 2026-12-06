#!/usr/bin/env python3
"""flightctl on QNX in QEMU, scripted: the 11 steps of docs/decisions.md FC-02, run once.

Boots the image through scripts/run-qemu.sh, drives the guest's serial console, runs `wdt-i6300esb` (never
armed), `devp-ivshmem -g 1000`, `flightctl` and `seu-inject` from /system/bin, and runs the host simulator
(`host/sim/sim_bridge.py --publish-every 2 --pace realtime --log --json --record-traj`, no fake guest) as
the host side. No HAM and no kicker. U:G is 1000:1000 (qnxuser).

Pass rules: the table in docs/decisions.md FC-02, copied here as checks. They are fixed before the run.
  1   `flightctl -P 0` and `flightctl -H -h 999` exit 2
  2   LEAST_PRIV ok:true, io_errno 1, wdt_errno 13; START uid U, sched "sporadic"; every flightctl record in
      the host log has a non-null t_guest_host_ns
  3   `flightctl -n 5` as root: LEAST_PRIV ok:false, wdt_errno 0; `wdtctl status`: armed 0
  4   sim 45 s, `flightctl -n 60`: ESC reaches GUEST (armed_fresh_cmds) within 3 s of START (host clock);
      at the sim's end final_pos within 0.10 m of (0,0,1), final_tilt_deg < 5, esc_mode GUEST, unsafe_cmds 0,
      safe_entries 0, evring_bad_json 0, evring_resyncs 0; EXIT: budget_blown_windows 0, events_dropped 0.
      Frame rule, as changed by FC-02a (decided by Maher after the first results were seen; it replaces the
      original "ESC missed_frames <= 1 % of the steps after arming"): (1) host frames never answered <= 1 % of the
      frames published after arming AND (2) host steps with a command >= 3 ms old <= 1 % of the steps after
      arming. Both come from the per-step trace of THIS run's step-4 simulator (analyze_missed_frames.analyse).
      The ESC's >= 2 ms missed_frames is still reported, with no limit.
  5   during step 4, pidin: control thread priority 40 sporadic, fault thread 20 FIFO
  6   while flying, the three invalid seu-inject messages return ok:false errno 22; no FAULT_RX for them; the
      flight continues (ESC GUEST, no safe entry)
  7   overrun (id 10, 3000 ms, 1500 us): FAULT_RX and FAULT_OVERRUN_BEGIN fault_id 10; BUDGET_BLOWN (10,
      tier 2) within 1.5 s of BEGIN (guest); FAULT_OVERRUN_END 2.9-3.3 s after BEGIN (guest); BUDGET_OK within
      1.5 s of END (guest); the process is still running afterwards
  8   seu bit 62 (id 20): SEU_FLIP then SEU_DETECTED (20, tier 1, check 1), ends by SIGABRT; restarted by
      this script it flies again: within 0.10 m of (0,0,1) 10 s later. The same with bit 1982: check 2.
      Reported only: bit 1600, detected or not
  9   crash (id 30): ok:true; FAULT_RX and FAULT_CRASH (30, tier 1) in the host log; ends by SIGSEGV
  10  hang (id 40): ok:true; FAULT_HANG (40, tier 2); 2 s later the process still exists and the simulator
      receives no new commands (fresh_cmds does not rise); then this script kills it
  11  (a) SIGTERM: EXIT with its counters, exit status 0. (b) while flying, devp-ivshmem is killed and
      restarted 1 s later: DEVP_ERROR, then DATA_RESUMED within 2 s of the restart, without restarting
      flightctl

How the rules are measured here (also fixed before the run):
  - Every flightctl instance runs with -v and its stderr goes to a file in the guest: the complete event list,
    including what the event ring cannot carry to the host (DEVP_ERROR while the driver is gone, events written
    when no simulator is reading). Host times and the host-log rules use the simulator's JSONL log. Times
    between two flightctl events use their guest stamps (CLOCK-01).
  - Every flightctl instance that gets past option parsing is started while a simulator reads the event ring.
  - FAULT_RX carries tier null by design; the tier in a rule applies to the other event it names.
  - "the flight continues" / "it flies again": besides the written conditions, new commands arrive
    (fresh_cmds rises).
  - "ends by SIGxxx": the guest shell's exit status is 128 + the signal number (SIGABRT 134, SIGSEGV 139).
  - Step 5: one `pidin -P flightctl` snapshot 15 s after START, before any fault message; control thread =
    tid 1 ("40s"), fault thread = tid 2 ("20f").
  - Step 10: fresh_cmds of the first STATS at least 100 ms after FAULT_HANG against the first STATS at least
    2000 ms after it (host clock).
  - Step 11: SIGTERM is `slay` (its default); "devp-ivshmem is killed" is SIGKILL; "the restart" is the host
    time at which this script sends the start command; DEVP_ERROR is read from flightctl's own output.

Every simulator also writes its per-step trace when `--sim-step-trace` is given (the step-4 simulator always does:
FC-02a needs it). From the traces: every gap of 5 host steps or more between two fresh commands is listed with its
length, host time and guest time (PAUSE-01), labelled `fault_gap` when a fault was injected inside it (a FAULT_RX of
an injected fault, the driver kill of step 11 (b), or the runner's own stop and restart of flightctl in step 11 (a);
the cause is named) and `guest_pause` otherwise; a gap between host steps of more than 100 ms is a VM stall flag,
and so is a `guest_pause` of more than 100 ms (EVID-02, flagged, never excluded).
At the first failed step the run stops; the steps after it are recorded as "not run". One JSON file with the
versions and the raw evidence is written; the serial transcript, the simulator logs and the QMP log go to
results/raw/. Timings are "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks.

Build first: `make -C apps/flightctl && make -C apps/seu-inject` (and the drivers and tools), then
`./tether build`. Run with the Python that has MuJoCo: `.venv/bin/python apps/flightctl/test/run_fc_qemu.py`.
Exit code 0 only if all 11 steps pass.

Proof runs for the priority drop (docs/decisions.md SCHED-06), added after the first run. Without these
options the behaviour is the 11-step run above.
  --steps 4,5       only steps 4 and 5 (the set-up still runs); the others are recorded "not run: not selected"
  --fc-opts "..."   appended to the options of every flightctl instance the steps start (not to the bad-option
                    calls of step 1), e.g. "-F -M 32"
  --sched-proof     boots the guest four times, each from a clean copy of the disk, and runs steps 4 and 5 in
                    each with the options of P1 to P4 of SCHED-06, then writes results/fc-sched-proof.json
                    with the verdict (--p2-max-repl, default
                    32, is P2's -M; the limit is SS_REPL_MAX, 65535 in the SDK header)
How the FEATURES events are summarised (fixed before the proof runs): from the complete -v output of the step-4
flightctl, one event per 10 ms window. The sums are over every FEATURES window of the instance, including the
tail after the simulator has ended (flightctl runs on to its -n 60); the share is passes_at_low_prio / passes;
cpu_permille p50 / p99 / max are nearest-rank percentiles over those windows. The same numbers over only the
windows with at least one frame are reported next to them, and so is the verdict they would give. The verdict
follows the SCHED-06 rules to the letter on the all-windows numbers; a number that is missing makes it
INCONCLUSIVE. With -F, flightctl sends one more event (one more block) every 10 ms, and the tail fills the
64 KiB event ring while no simulator reads it, so EXIT events_dropped is above 0 in those runs; the step-4 check
EXIT_events_dropped_0 is therefore expected to fail in them.
VM stalls over 100 ms (EVID-02) are flagged in the JSON and the run counts anyway. Host clock: a gap between two
simulator STATS records longer than the usual gap plus 100 ms; a HOST_LAG record over 100 ms; in step 4 only (its
simulator ends while flightctl still answers) the ESC's longest gap between answers (max_stale_ms, simulator time
paced by the host clock) over 100 ms. Guest clock, with -F
only: a FEATURES window whose longest frame gap (max_interarrival_us, the driver's capture stamps) is over
100 ms, or two FEATURES events more than 110 ms apart. Each flag names its clock, when it began and how long.
A guest flag is not proof of a VM stall: a control thread starved for 100 ms looks the same from inside.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import mmap
import os
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[3]
for sub in (("tools", "envcheck"), ("tools", "killtest"), ("tools", "wdtctl"), ("host", "qmp"), ("host", "bridge")):
    sys.path.insert(0, str(REPO.joinpath(*sub)))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import abi  # noqa: E402
import analyze_missed_frames as amf  # noqa: E402
from run_a import TimedConsole  # noqa: E402
from run_wdt_qemu import Qmp, Run, key_lines, last_event, sha256  # noqa: E402

SIM_SCRIPT = REPO / "host" / "sim" / "sim_bridge.py"
USER_ID, GROUP_ID = 1000, 1000
REF = (0.0, 0.0, 1.0)

ARM_WITHIN_MS = 3000.0
POS_LIMIT_M = 0.10
TILT_LIMIT_DEG = 5.0
MAX_NEVER_ANSWERED_PERCENT = 1.0  # FC-02a (1): host frames never answered
MAX_LATE_3_MS_PERCENT = 1.0       # FC-02a (2): host steps with a command >= 3 ms old
LONG_GAP_STEPS = 5                # PAUSE-01: gaps of this many host steps or more are listed
BLOWN_WITHIN_S = 1.5
OVERRUN_END_WINDOW_S = (2.9, 3.3)
OK_WITHIN_S = 1.5
RESUME_WITHIN_S = 2.0
SIGABRT_STATUS, SIGSEGV_STATUS = 134, 139
EXIT_COUNTERS = ("frames", "timeouts", "stale_episodes", "budget_blown_windows", "events_dropped")
INVALID_MESSAGES = ((1, "overrun", 0, 1500), (2, "crash", 5, None), (3, "seu", 2048, None))
STALL_MS = 100.0
FEATURES_GAP_MS = 110.0  # FEATURES events are 10 ms apart; 100 ms more than that
LOW_SHARE_CONFIRM, LOW_SHARE_FIXED, CPU_P99_LIMIT = 0.01, 0.001, 150  # SCHED-06 rules 1, 2 and 3
PROOF_RUNS = (("P1", "-s sporadic -B 500 -R 2000 -M 4 -F"), ("P2", "-s sporadic -B 500 -R 2000 -M {p2} -F"),
              ("P3", "-s sporadic -B 1500 -R 2000 -M 4 -F"), ("P4", "-s fifo -P 40 -F"))
SIM_STEP_TRACE = False  # --sim-step-trace: every simulator also writes its per-step trace
SPORADIC_LIMIT = {
    "sdk_header": "usr/include/limits.h of SDP 8.0.6: '#define _POSIX_SS_REPL_MAX 4' (line 170) and "
                  "'#define SS_REPL_MAX USHRT_MAX' (line 171)",
    "doc": "QNX SDP 8.0 C Library Reference, sched_param, read 2026-12-06 "
           "(https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/sched_param.html): "
           "sched_ss_max_repl is the most replenishments that will be scheduled, typically one per blocking "
           "operation; after that many blocks the thread drops to its low priority until its budget is "
           "replenished; it must be smaller than SS_REPL_MAX.",
}

STEP_TITLES = {
    "1": "bad options", "2": "start-up and least privilege", "3": "negative control: the self-check can fail",
    "4": "hover from QNX", "5": "scheduling", "6": "fault message validation", "7": "overrun",
    "8": "SEU detected, fail-stop", "9": "crash", "10": "hang", "11": "clean stop and driver restart",
}

Record = dict[str, Any]


class StepFailed(Exception):
    pass


# ---------------------------------------------------------------------------------------------------------
# Pure helpers and checks (no guest, no simulator), so that they can be tried with made-up records.
# ---------------------------------------------------------------------------------------------------------
def fc(records: list[Record], event: str, **match: Any) -> list[Record]:
    """flightctl records of one event that match the given fields."""
    return [r for r in records if r.get("src") == "flightctl" and r.get("event") == event
            and all(r.get(k) == v for k, v in match.items())]


def first(records: list[Record]) -> Record:
    return records[0] if records else {}


def guest_seconds(a: Record, b: Record, key: str = "t_guest_ns") -> float | None:
    """b - a on the guest clock, in seconds; None if either record or stamp is missing."""
    if not a or not b or a.get(key) is None or b.get(key) is None:
        return None
    return (b[key] - a[key]) / 1e9


def parse_events(text: str) -> list[Record]:
    """The JSON lines in flightctl's own -v output; other lines (warnings, shell messages) are skipped."""
    found = []
    for line in text.splitlines():
        at = line.find('{"t_mono_ns":')
        if at < 0:
            continue
        try:
            found.append(json.loads(line[at:].strip()))
        except ValueError:
            continue
    return found


def stale_episodes(events: list[Record]) -> list[Record]:
    """DATA_STALE / DATA_RESUMED pairs from one instance's own event list (guest stamps)."""
    episodes: list[Record] = []
    begun: Record | None = None
    for e in events:
        if e.get("event") == "DATA_STALE":
            begun = e
        elif e.get("event") == "DATA_RESUMED":
            episodes.append({"stale_t_guest_ns": begun.get("t_mono_ns") if begun else None,
                             "resumed_t_guest_ns": e.get("t_mono_ns"), "stale_ms": e.get("stale_ms")})
            begun = None
    if begun is not None:
        episodes.append({"stale_t_guest_ns": begun.get("t_mono_ns"), "resumed_t_guest_ns": None, "stale_ms": None})
    return episodes


def distance_m(qpos: list[float]) -> float:
    return math.dist(qpos[:3], REF)


def row_at(traj: list[Record], t_mono_ns: int, tolerance_ns: int = 50_000_000) -> Record:
    """The trajectory row closest to a host time; {} if none lies within the tolerance."""
    if not traj:
        return {}
    best = min(traj, key=lambda r: abs(r["t_mono_ns"] - t_mono_ns))
    return best if abs(best["t_mono_ns"] - t_mono_ns) <= tolerance_ns else {}


def pidin_threads(text: str, name: str = "flightctl") -> dict[tuple[int, int], tuple[int, str]]:
    """{(pid, tid): (priority, policy letter)} from `pidin` lines of one program."""
    rx = re.compile(r"^\s*(\d+)\s+(\d+)\s+\S*\b" + re.escape(name) + r"\s+(\d+)([a-z?])\s", re.M)
    return {(int(m[1]), int(m[2])): (int(m[3]), m[4]) for m in rx.finditer(text)}


def pids_of(pidin_arg_text: str, name: str) -> list[int]:
    rx = re.compile(r"^\s*(\d+)\s+\S*\b" + re.escape(name) + r"(?=\s|$)", re.M)
    return [int(m[1]) for m in rx.finditer(pidin_arg_text)]


def check_step2(host: list[Record]) -> dict[str, bool]:
    mine = [r for r in host if r.get("src") == "flightctl"]
    lp, start = first(fc(host, "LEAST_PRIV")), first(fc(host, "START"))
    return {
        "least_priv_ok_true": lp.get("ok") is True,
        "least_priv_io_errno_1_EPERM": lp.get("io_errno") == 1,
        "least_priv_wdt_errno_13_EACCES": lp.get("wdt_errno") == 13,
        "start_uid_is_the_test_user": start.get("uid") == USER_ID,
        "start_sched_sporadic": start.get("sched") == "sporadic",
        "every_flightctl_record_in_the_host_log_has_t_guest_host_ns":
            bool(mine) and all(r.get("t_guest_host_ns") is not None for r in mine),
    }


def check_step3(host: list[Record], wdt_status: Record) -> dict[str, bool]:
    lp = first(fc(host, "LEAST_PRIV"))
    return {
        "least_priv_ok_false": lp.get("ok") is False,
        "least_priv_wdt_errno_0": lp.get("wdt_errno") == 0,
        "watchdog_still_not_armed": wdt_status.get("armed") == 0,
    }


def step4_frame_measures(meta: Record, cols: dict[str, list[int]]) -> Record:
    """FC-02a: the two measures that replace "ESC missed_frames <= 1 %" as step 4's frame rule, from the per-step
    trace of the step-4 simulator, plus the ESC's >= 2 ms count (reported, no limit) and the whole analysis.

    (1) frames never answered, over the host frames published after arming; (2) host steps with a command at least
    3 ms old, over the steps after arming. Exact integer comparisons against 1 %."""
    analysis = amf.analyse(meta, cols)
    if "error" in analysis:
        return {"error": analysis["error"], "analysis": analysis}
    nv, st = analysis["1_frames_never_answered"], analysis["2_stale_age_at_missed_steps"]
    frames, never = nv["host_frames_after_arming"], nv["never_answered"]
    after, late3 = analysis["steps_after_arming"], st["missed_steps_if_a_miss_needed_a_command_at_least_3_ms_old"]
    missed = analysis["missed_frames"]["missed"]

    def pct(n: int, d: int) -> float | None:
        return round(100.0 * n / d, 4) if d > 0 else None

    return {
        "frames_never_answered": {"never_answered": never, "host_frames_after_arming": frames,
                                  "percent": pct(never, frames), "limit_percent": MAX_NEVER_ANSWERED_PERCENT,
                                  "ok": frames > 0 and never * 100 <= MAX_NEVER_ANSWERED_PERCENT * frames},
        "steps_with_a_command_3_ms_old_or_more": {"steps": late3, "steps_after_arming": after,
                                                  "percent": pct(late3, after), "limit_percent": MAX_LATE_3_MS_PERCENT,
                                                  "longest_command_age_ms_at_a_missed_step": st["longest_ms"],
                                                  "ok": after > 0 and late3 * 100 <= MAX_LATE_3_MS_PERCENT * after},
        "esc_missed_frames_at_least_2_ms_reported_no_limit": {"missed": missed, "steps_after_arming": after,
                                                              "percent": pct(missed, after)},
        "trace_rows": analysis["trace_rows"],
        "analysis": analysis,
    }


def check_step4(summary: Record, start: Record, arm: Record, exit_event: Record,
                frames: Record | None = None) -> tuple[dict[str, bool], Record]:
    arm_ms = ((arm["t_mono_ns"] - start["t_mono_ns"]) / 1e6) if arm and start else None
    after = (summary.get("steps", 0) - int(round(arm.get("sim_time_ns", 0) / 1e6))) if arm else 0
    missed = summary.get("missed_frames")
    pos = summary.get("final_pos")
    dist = distance_m(pos) if pos else None
    frames = frames or {}
    checks = {
        "esc_GUEST_by_armed_fresh_cmds_within_3_s_of_START":
            arm.get("reason") == "armed_fresh_cmds" and arm_ms is not None and arm_ms <= ARM_WITHIN_MS,
        "final_pos_within_0_10_m_of_the_reference": dist is not None and dist <= POS_LIMIT_M,
        "final_tilt_under_5_deg": summary.get("final_tilt_deg") is not None
                                  and summary["final_tilt_deg"] < TILT_LIMIT_DEG,
        "esc_mode_GUEST": summary.get("esc_mode") == "GUEST",
        "unsafe_cmds_0": summary.get("unsafe_cmds") == 0,
        "safe_entries_0": summary.get("safe_entries") == 0,
        # FC-02a: replaces "missed_frames <= 1 % of the steps after arming"; both from this run's step trace
        "frames_never_answered_at_most_1_percent_of_the_frames_after_arming":
            (frames.get("frames_never_answered") or {}).get("ok") is True,
        "host_steps_with_a_command_3_ms_old_or_more_at_most_1_percent_of_the_steps_after_arming":
            (frames.get("steps_with_a_command_3_ms_old_or_more") or {}).get("ok") is True,
        "evring_bad_json_0": summary.get("evring_bad_json") == 0,
        "evring_resyncs_0": summary.get("evring_resyncs") == 0,
        "EXIT_budget_blown_windows_0": exit_event.get("budget_blown_windows") == 0,
        "EXIT_events_dropped_0": exit_event.get("events_dropped") == 0,
    }
    info = {"arm_after_start_ms_host": None if arm_ms is None else round(arm_ms, 1),
            "final_distance_m": None if dist is None else round(dist, 4), "steps_after_arming": after,
            "missed_frames": missed,
            "missed_share": round(missed / after, 6) if missed is not None and after > 0 else None,
            "missed_percent": round(100.0 * missed / after, 3) if missed is not None and after > 0 else None,
            "missed_frames_note": "the ESC's count of host steps with a command >= 2 ms old (simulator summary); "
                                  "reported with no limit since FC-02a",
            "frame_rule_FC_02a": {k: v for k, v in frames.items() if k != "analysis"} or
                                 {"error": "no step trace for the step-4 simulator"}}
    return checks, info


def check_step5(threads: dict[tuple[int, int], tuple[int, str]]) -> dict[str, bool]:
    by_tid = {tid: v for (_, tid), v in threads.items()}
    return {
        "one_process": len({pid for pid, _ in threads}) == 1,
        "control_thread_priority_40_sporadic": by_tid.get(1) == (40, "s"),
        "fault_thread_priority_20_fifo": by_tid.get(2) == (20, "f"),
    }


def check_step7(host: list[Record], still_running: bool) -> tuple[dict[str, bool], Record]:
    rx = first(fc(host, "FAULT_RX", fault_id=10))
    begin = first(fc(host, "FAULT_OVERRUN_BEGIN", fault_id=10))
    blown = first(fc(host, "BUDGET_BLOWN", fault_id=10, tier=2))
    end = first(fc(host, "FAULT_OVERRUN_END"))
    ok = first([r for r in fc(host, "BUDGET_OK") if end and r.get("t_guest_ns", 0) >= end.get("t_guest_ns", 0)])
    to_blown, to_end, to_ok = guest_seconds(begin, blown), guest_seconds(begin, end), guest_seconds(end, ok)
    checks = {
        "FAULT_RX_fault_id_10": bool(rx),
        "FAULT_OVERRUN_BEGIN_fault_id_10": bool(begin),
        "BUDGET_BLOWN_id_10_tier_2_within_1_5_s_of_BEGIN": to_blown is not None and 0 <= to_blown <= BLOWN_WITHIN_S,
        "FAULT_OVERRUN_END_2_9_to_3_3_s_after_BEGIN":
            to_end is not None and OVERRUN_END_WINDOW_S[0] <= to_end <= OVERRUN_END_WINDOW_S[1],
        "BUDGET_OK_within_1_5_s_of_END": to_ok is not None and 0 <= to_ok <= OK_WITHIN_S,
        "process_still_running_afterwards": still_running,
    }
    info = {"begin_to_BUDGET_BLOWN_s_guest": to_blown, "begin_to_END_s_guest": to_end,
            "end_to_BUDGET_OK_s_guest": to_ok, "cpu_permille_blown": blown.get("cpu_permille"),
            "cpu_permille_ok": ok.get("cpu_permille")}
    return checks, info


def check_seu(host: list[Record], fault_id: int, bit: int, check: int, status: int | None) -> dict[str, bool]:
    flips = fc(host, "SEU_FLIP", fault_id=fault_id, bit=bit)
    found = fc(host, "SEU_DETECTED", fault_id=fault_id, tier=1, check=check)
    order = bool(flips) and bool(found) and host.index(flips[0]) < host.index(found[0])
    return {
        f"bit_{bit}_SEU_FLIP": bool(flips),
        f"bit_{bit}_SEU_DETECTED_tier_1_check_{check}_after_the_flip": order,
        f"bit_{bit}_ends_by_SIGABRT": status == SIGABRT_STATUS,
    }


def check_flies_again(row: Record, fresh_before: int, fresh_after: int, label: str) -> dict[str, bool]:
    return {
        f"{label}_new_commands_arrive": fresh_after > fresh_before,
        f"{label}_within_0_10_m_10_s_after_restart": bool(row) and distance_m(row["qpos"]) <= POS_LIMIT_M,
    }


def check_step9(result: Record, host: list[Record], status: int | None) -> dict[str, bool]:
    return {
        "seu_inject_ok_true": result.get("ok") is True,
        "FAULT_RX_fault_id_30_in_the_host_log": bool(fc(host, "FAULT_RX", fault_id=30)),
        "FAULT_CRASH_id_30_tier_1_in_the_host_log": bool(fc(host, "FAULT_CRASH", fault_id=30, tier=1)),
        "ends_by_SIGSEGV": status == SIGSEGV_STATUS,
    }


def stats_after(records: list[Record], t_mono_ns: int) -> Record:
    """The first STATS record at least at this host time."""
    return first([r for r in records if r.get("event") == "STATS" and r.get("t_mono_ns", 0) >= t_mono_ns])


def check_step10(result: Record, hang: Record, a: Record, b: Record, exists: bool) -> dict[str, bool]:
    return {
        "seu_inject_ok_true": result.get("ok") is True,
        "FAULT_HANG_id_40_tier_2": hang.get("fault_id") == 40 and hang.get("tier") == 2,
        "process_still_exists_2_s_later": exists,
        "fresh_cmds_does_not_rise": bool(a) and bool(b) and b.get("fresh_cmds") == a.get("fresh_cmds"),
    }


def check_step11a(status: int | None, exit_event: Record) -> dict[str, bool]:
    return {
        "a_EXIT_with_its_counters": all(isinstance(exit_event.get(k), int) for k in EXIT_COUNTERS),
        "a_exit_status_0": status == 0,
    }


def check_step11b(own: list[Record], host: list[Record], t_restart_ns: int, pid_start: int | None,
                  pids_after: list[int]) -> tuple[dict[str, bool], Record]:
    names = [e.get("event") for e in own]
    err_at = names.index("DEVP_ERROR") if "DEVP_ERROR" in names else None
    resumed_later = err_at is not None and "DATA_RESUMED" in names[err_at + 1:]
    resumed = first([r for r in fc(host, "DATA_RESUMED") if r.get("t_mono_ns", 0) >= t_restart_ns])
    seconds = (resumed["t_mono_ns"] - t_restart_ns) / 1e9 if resumed else None
    checks = {
        "b_DEVP_ERROR": err_at is not None,
        "b_DATA_RESUMED_after_DEVP_ERROR": resumed_later,
        "b_DATA_RESUMED_within_2_s_of_the_restart": seconds is not None and seconds <= RESUME_WITHIN_S,
        "b_flightctl_not_restarted": pid_start is not None and pids_after == [pid_start],
    }
    info = {"restart_to_DATA_RESUMED_s_host": None if seconds is None else round(seconds, 3),
            "stale_ms_reported": resumed.get("stale_ms")}
    return checks, info


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile, q in (0, 100]; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(q / 100.0 * len(ordered))) - 1]


def low_prio_totals(windows: list[Record]) -> Record:
    """Sums over FEATURES windows: passes, passes at the sporadic low priority, and their share."""
    passes = sum(int(w.get("passes", 0)) for w in windows)
    low = sum(int(w.get("passes_at_low_prio", 0)) for w in windows)
    cpu = [float(w["cpu_permille"]) for w in windows if isinstance(w.get("cpu_permille"), (int, float))]
    return {"windows": len(windows), "passes": passes, "passes_at_low_prio": low,
            "low_prio_share": (low / passes) if passes > 0 else None,
            "low_prio_percent": round(100.0 * low / passes, 4) if passes > 0 else None,
            "windows_with_a_low_prio_pass": sum(1 for w in windows if int(w.get("passes_at_low_prio", 0)) > 0),
            "cpu_permille": {"p50": percentile(cpu, 50), "p99": percentile(cpu, 99), "max": max(cpu) if cpu else None}}


def features_summary(events: list[Record]) -> Record:
    """The FEATURES events of one flightctl instance (its own -v output), summed as the docstring says."""
    wins = [e for e in events if e.get("event") == "FEATURES"]
    if not wins:
        return {"windows": 0}
    ia = [float(w["max_interarrival_us"]) for w in wins if isinstance(w.get("max_interarrival_us"), (int, float))]
    return {**low_prio_totals(wins),
            "windows_with_frames_only": low_prio_totals([w for w in wins if int(w.get("frames", 0)) > 0]),
            "frames": sum(int(w.get("frames", 0)) for w in wins),
            "timeouts": sum(int(w.get("timeouts", 0)) for w in wins),
            "max_interarrival_us_max": max(ia) if ia else None,
            "first_window_t_guest_ns": wins[0].get("t_mono_ns"), "last_window_t_guest_ns": wins[-1].get("t_mono_ns")}


def find_stalls(sim_records: list[Record], own: list[Record], esc_gaps: bool = False) -> list[Record]:
    """VM stalls over 100 ms (EVID-02), flagged with their clock, when and how long; nothing is excluded.

    esc_gaps: also report the ESC's longest gap between answers. Only for a simulator that ends while flightctl
    still answers (step 4): when flightctl exits first, the silence that follows is not a stall."""
    stalls: list[Record] = []
    stats = [r for r in sim_records if r.get("event") == "STATS" and isinstance(r.get("t_mono_ns"), int)]
    gaps = [(a, (b["t_mono_ns"] - a["t_mono_ns"]) / 1e6) for a, b in zip(stats, stats[1:])]
    usual = percentile([g for _, g in gaps], 50)
    for a, gap in gaps:
        if usual is not None and gap - usual > STALL_MS:
            stalls.append({"source": "simulator_STATS_gap", "clock": "host", "t_host_ns": a["t_mono_ns"],
                           "sim_time_s": round(a.get("sim_time_ns", 0) / 1e9, 3), "stall_ms": round(gap - usual, 1),
                           "gap_ms": round(gap, 1), "usual_gap_ms": round(usual, 1)})
    for r in sim_records:
        if r.get("event") == "HOST_LAG" and isinstance(r.get("lag_ms"), (int, float)) and r["lag_ms"] > STALL_MS:
            stalls.append({"source": "simulator_HOST_LAG", "clock": "host", "t_host_ns": r.get("t_mono_ns"),
                           "sim_time_s": round(r.get("sim_time_ns", 0) / 1e9, 3), "stall_ms": r["lag_ms"]})
    longest = 0.0
    for r in stats if esc_gaps else []:  # max_stale_ms only grows: report each new maximum above 100 ms
        m = r.get("max_stale_ms")
        if isinstance(m, (int, float)) and m > STALL_MS and m > longest:
            longest = float(m)
            stalls.append({"source": "ESC_longest_gap_between_answers", "clock": "simulator time paced by host",
                           "t_host_ns_of_the_STATS_record": r["t_mono_ns"], "gap_ms": m})
    feats = [e for e in own if e.get("event") == "FEATURES"]
    for e in feats:
        ia = e.get("max_interarrival_us")
        if isinstance(ia, (int, float)) and ia > STALL_MS * 1000.0:
            stalls.append({"source": "flightctl_FEATURES_max_interarrival", "clock": "guest",
                           "t_guest_ns_of_the_window_end": e.get("t_mono_ns"), "gap_ms": round(ia / 1000.0, 3)})
    for a, b in zip(feats, feats[1:]):
        if isinstance(a.get("t_mono_ns"), int) and isinstance(b.get("t_mono_ns"), int):
            gap = (b["t_mono_ns"] - a["t_mono_ns"]) / 1e6
            if gap > FEATURES_GAP_MS:
                stalls.append({"source": "flightctl_FEATURES_gap", "clock": "guest", "t_guest_ns": a["t_mono_ns"],
                               "gap_ms": round(gap, 1)})
    return stalls


Window = tuple[int, int, str]  # host ns from, host ns to, what was injected


def fault_windows(records: list[Record], extra: list[Window] | None = None) -> list[Window]:
    """Host-time windows in which a fault was injected (PAUSE-01), from one simulator's host log.

    Each FAULT_RX of an injected fault (invalid messages produce none) opens a window at the host time the
    simulator read it, 50 ms early. It closes 1 s after the next START of flightctl (a restart ends the gap), or
    0.5 s after BUDGET_OK (an overrun), or 3 s later if neither follows. `extra` adds windows the runner knows
    about (step 11)."""
    flight = [r for r in records if r.get("src") == "flightctl" and isinstance(r.get("t_mono_ns"), int)]
    out: list[Window] = []
    for rx in (r for r in flight if r.get("event") == "FAULT_RX"):
        t0 = rx["t_mono_ns"]
        restart = next((r for r in flight if r.get("event") == "START" and r["t_mono_ns"] > t0), None)
        ok = next((r for r in flight if r.get("event") == "BUDGET_OK" and r["t_mono_ns"] > t0), None)
        hi = (restart["t_mono_ns"] + 1_000_000_000 if restart else
              ok["t_mono_ns"] + 500_000_000 if ok else t0 + 3_000_000_000)
        out.append((t0 - 50_000_000, hi, f"FAULT_RX fault_id {rx.get('fault_id')}"))
    return out + list(extra or [])


def command_gaps(cols: dict[str, list[int]], windows: list[Window]) -> list[Record]:
    """Gaps of LONG_GAP_STEPS host steps or more between two fresh commands, labelled (PAUSE-01): `fault_gap` if a
    fault window overlaps the gap, else `guest_pause`. Times: host ns, and the guest stamps of the two commands."""
    fresh = [i for i, v in enumerate(cols["fresh"]) if v]
    t = cols["t_host_start_ns"]
    out: list[Record] = []
    for a, b in zip(fresh, fresh[1:]):
        if b - a < LONG_GAP_STEPS:
            continue
        t0, t1 = t[a], t[b]
        causes = [w[2] for w in windows if t0 < w[1] and t1 > w[0]]
        ga, gb = cols["guest_mono_ns"][a], cols["guest_mono_ns"][b]
        out.append({"label": "fault_gap" if causes else "guest_pause", "cause": causes or None,
                    "gap_steps": b - a, "gap_ms_host": round((t1 - t0) / 1e6, 3),
                    "t_host_ns_of_the_last_command_before": t0, "t_host_ns_of_the_next_command": t1,
                    "guest_clock_ns_of_the_last_command_before": ga if ga >= 0 else None,
                    "guest_clock_ns_of_the_next_command": gb if gb >= 0 else None,
                    "guest_gap_ms_guest_clock": round((gb - ga) / 1e6, 3) if ga >= 0 and gb >= 0 else None})
    return out


def host_step_stalls(cols: dict[str, list[int]]) -> list[Record]:
    """Host clock: a gap of more than 100 ms between two host steps (EVID-02)."""
    t = cols["t_host_start_ns"]
    return [{"source": "step_trace_host_step_gap", "clock": "host", "t_host_ns": t[i],
             "gap_ms": round((t[i + 1] - t[i]) / 1e6, 1)} for i in range(len(t) - 1) if t[i + 1] - t[i] > STALL_MS * 1e6]


def trace_report(trace_path: Path, records: list[Record], extra: list[Window] | None = None) -> Record:
    """Everything one simulator's per-step trace adds: the gap list (PAUSE-01) and the stall flags (EVID-02)."""
    meta, cols = amf.read_trace(trace_path)
    gaps = command_gaps(cols, fault_windows(records, extra))
    stalls = [{"found_in": "the per-step trace", **s} for s in host_step_stalls(cols)]
    stalls += [{"found_in": "the per-step trace", "source": "guest_pause_over_100_ms", "clock": "host and guest",
                "gap_ms_host": g["gap_ms_host"], "guest_gap_ms_guest_clock": g["guest_gap_ms_guest_clock"],
                "t_host_ns": g["t_host_ns_of_the_last_command_before"],
                "note": "a command gap that no injected fault explains; not proof of a VM stall"}
               for g in gaps if g["label"] == "guest_pause" and g["gap_ms_host"] > STALL_MS]
    return {"rows": meta["rows"], "file": rel(trace_path), "gaps": gaps, "stalls": stalls}


def thin(records: list[Record]) -> list[Record]:
    """Without the per-10 ms FEATURES records; they stay complete in the raw files (results/raw, git-ignored)."""
    return [x for x in records if x.get("event") != "FEATURES"]


def sched_verdict(feats: dict[str, Record], windows_with_frames_only: bool = False) -> Record:
    """The SCHED-06 verdict, rule by rule; a missing number makes it INCONCLUSIVE."""
    def pick(run: str) -> Record:
        f = feats.get(run) or {}
        return (f.get("windows_with_frames_only") or {}) if windows_with_frames_only else f

    s1, s2, s3 = (pick(r).get("low_prio_share") for r in ("P1", "P2", "P3"))
    c1 = (pick("P1").get("cpu_permille") or {}).get("p99")
    rules = {
        "1_P1_passes_at_low_prio_at_least_1_percent_of_passes": None if s1 is None else s1 >= LOW_SHARE_CONFIRM,
        "2_P2_passes_at_low_prio_at_most_0_1_percent_of_passes": None if s2 is None else s2 <= LOW_SHARE_FIXED,
        "3_P1_cpu_permille_p99_at_most_150": None if c1 is None else c1 <= CPU_P99_LIMIT,
        "4_P3_low_prio_share_at_least_half_of_P1": None if s1 is None or s3 is None else s3 >= 0.5 * s1,
    }
    values = list(rules.values())
    if any(v is None for v in values):
        verdict = "INCONCLUSIVE"
    elif all(values):
        verdict = "CONFIRMED"
    elif not values[1] or not values[2]:
        verdict = "REJECTED"
    else:
        verdict = "INCONCLUSIVE"
    pct = lambda s: None if s is None else round(100.0 * s, 4)  # noqa: E731
    return {"verdict": verdict, "rules": rules,
            "four_numbers": {"P1_low_prio_percent": pct(s1), "P2_low_prio_percent": pct(s2),
                             "P1_cpu_permille_p99": c1, "P3_low_prio_percent": pct(s3)},
            "missing_data": [k for k, v in rules.items() if v is None]}


# ---------------------------------------------------------------------------------------------------------
# Host side: shared memory and simulator
# ---------------------------------------------------------------------------------------------------------
def drain_ring(shm: str) -> list[str]:
    """Read what is left in the event ring (events written while no simulator was running)."""
    with open(shm, "r+b") as f, mmap.mmap(f.fileno(), 0) as mm:
        if struct.unpack_from("<I", mm, 0)[0] == 0 and struct.unpack_from("<I", mm, abi.OFF_EVRING)[0] == 0:
            return []
        bridge = abi.Bridge(mm)
        try:
            return [r.decode("utf-8", errors="replace") for r in bridge.read_events().records]
        finally:
            bridge.release()


def repair_host_seq(shm: str) -> bool:
    """A simulator stopped by a signal in the middle of a write leaves host_seq odd; finish that write."""
    with open(shm, "r+b") as f, mmap.mmap(f.fileno(), 0) as mm:
        off = abi.OFF_HDR + abi.HDR_OFFSETS["host_seq"]
        (seq,) = struct.unpack_from("<Q", mm, off)
        if seq & 1:
            struct.pack_into("<Q", mm, off, seq + 1)
        return bool(seq & 1)


class Sim:
    """One run of host/sim/sim_bridge.py with its JSONL log, summary and trajectory."""

    def __init__(self, name: str, seconds: float, shm: str, raw_dir: Path) -> None:
        base = raw_dir / f"fc-{name}"
        self.name = name
        self.log_path = Path(f"{base}-log.jsonl")
        self.json_path = Path(f"{base}-summary.json")
        self.traj_path = Path(f"{base}-traj.jsonl")
        self.out_path = Path(f"{base}-sim-output.txt")
        for p in (self.log_path, self.json_path, self.traj_path, self.out_path):
            p.unlink(missing_ok=True)
        self.args = ["--shm", shm, "--seconds", str(seconds), "--publish-every", "2", "--pace", "realtime",
                     "--log", str(self.log_path), "--json", str(self.json_path),
                     "--record-traj", str(self.traj_path)]
        self.step_trace_path = Path(f"{base}-steps.bin")  # with --sim-step-trace; always for step 4 (FC-02a)
        self.step_trace_path.unlink(missing_ok=True)
        if SIM_STEP_TRACE or name == "s4":
            self.args += ["--step-trace", str(self.step_trace_path)]
        self._records: list[Record] = []
        self._pos, self._partial = 0, b""
        with self.out_path.open("w") as out:
            self.proc = subprocess.Popen([sys.executable, str(SIM_SCRIPT), *self.args], cwd=REPO, stdout=out,
                                         stderr=subprocess.STDOUT,
                                         preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))

    def records(self) -> list[Record]:
        if self.log_path.exists():
            with self.log_path.open("rb") as f:
                f.seek(self._pos)
                data = self._partial + f.read()
                self._pos = f.tell()
            *lines, self._partial = data.split(b"\n")
            self._records.extend(json.loads(ln) for ln in lines if ln.strip())
        return self._records

    def mark(self) -> int:
        return len(self.records())

    def wait(self, pred: Callable[[Record], bool], timeout: float, after: int = 0) -> Record:
        """The first record from index `after` on that matches, or {} after the timeout."""
        end, i = time.monotonic() + timeout, after
        while True:
            records = self.records()
            while i < len(records):
                if pred(records[i]):
                    return records[i]
                i += 1
            if time.monotonic() >= end:
                return {}
            time.sleep(0.02)

    def wait_event(self, event: str, timeout: float, after: int = 0, **match: Any) -> Record:
        return self.wait(lambda r: r.get("src") == "flightctl" and r.get("event") == event
                         and all(r.get(k) == v for k, v in match.items()), timeout, after)

    def stats(self) -> Record:
        return next((r for r in reversed(self.records()) if r.get("event") == "STATS"), {})

    def wait_new_commands(self, timeout: float) -> bool:
        base = self.stats().get("fresh_cmds", 0)
        return bool(self.wait(lambda r: r.get("event") == "STATS" and r.get("fresh_cmds", 0) > base, timeout,
                              self.mark()))

    def traj(self) -> list[Record]:
        if not self.traj_path.exists():
            return []
        lines = self.traj_path.read_bytes().split(b"\n")[:-1]  # the last piece may be half a line
        return [json.loads(ln) for ln in lines if ln.strip()]

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # lets the simulator flush its trajectory
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def sleep_until(t_mono_ns: int) -> None:
    time.sleep(max(0.0, (t_mono_ns - time.monotonic_ns()) / 1e9))


def rel(path: Path) -> str:
    """A path inside the repository as a repository-relative string, otherwise the bare file name."""
    try:
        return str(Path(path).resolve().relative_to(REPO))
    except ValueError:
        return Path(path).name


# ---------------------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------------------
class Fc(Run):
    def __init__(self, console: TimedConsole, qmp: Qmp, boot_timeout: float, shm: str, raw_dir: Path,
                 only: set[str] | None = None, fc_opts: str = "") -> None:
        super().__init__(console, qmp, boot_timeout)
        self.shm, self.raw_dir = shm, raw_dir
        self.only, self.fc_opts = only, fc_opts  # only: the steps selected (None: all 11); fc_opts: appended
        self.sim: Sim | None = None
        self.sims: dict[str, Record] = {}
        self.instances: dict[str, Record] = {}
        self.leftovers: list[Record] = []
        self.guest: dict[str, str] = {}
        self.step4_stalls: list[Record] = []
        self.extra_windows: dict[str, list[Window]] = {}  # fault windows the runner knows about, by simulator name

    def step(self, n: str, checks: dict[str, bool], keys: list[str], outputs: dict[str, Any], **extra: Any) -> None:
        if not self.record(n, STEP_TITLES[n], checks, keys, outputs, **extra):
            raise StepFailed(f"step {n} failed")

    # ---- simulator ----
    def new_sim(self, name: str, seconds: float = 300.0) -> Sim:
        self.end_sim()
        self.sim = Sim(name, seconds, self.shm, self.raw_dir)
        if not self.sim.wait(lambda r: r.get("event") == "STATS", 60.0):
            raise RuntimeError(f"simulator {name} did not start")
        return self.sim

    def end_sim(self) -> None:
        if self.sim is None:
            return
        self.sim.stop()
        entry: Record = {"args": self.sim.args, "records": len(self.sim.records()),
                         "exit_status": self.sim.proc.returncode,
                         "flightctl_records": [r for r in thin(self.sim.records()) if r.get("src") == "flightctl"],
                         "other_records": [r for r in self.sim.records()
                                           if r.get("src") != "flightctl" and r.get("event") != "STATS"],
                         "last_stats": self.sim.stats(),
                         "vm_stalls_over_100_ms": find_stalls(self.sim.records(), [])}
        left_out = sum(1 for r in self.sim.records() if r.get("event") == "FEATURES")
        if left_out:
            entry["features_records_left_out_of_this_json"] = left_out
            entry["complete_host_log"] = rel(self.sim.log_path)
        if self.sim.json_path.exists():
            entry["summary"] = json.loads(self.sim.json_path.read_text(encoding="utf-8"))
        if self.sim.step_trace_path.exists():
            entry["step_trace_file"] = rel(self.sim.step_trace_path)  # raw, git-ignored
            try:
                tr = trace_report(self.sim.step_trace_path, self.sim.records(),
                                  self.extra_windows.get(self.sim.name))
                entry["step_trace"] = {"rows": tr["rows"], "file": tr["file"]}
                entry["command_gaps_of_5_or_more_host_steps"] = tr["gaps"]
                entry["vm_stalls_over_100_ms"] += tr["stalls"]
            except (OSError, ValueError, KeyError) as err:  # a damaged trace is recorded, never silently skipped
                entry["step_trace_error"] = repr(err)
        entry["host_seq_repaired"] = repair_host_seq(self.shm)
        self.sims[self.sim.name] = entry
        self.drain(f"after simulator {self.sim.name}")
        self.sim = None

    def drain(self, when: str) -> None:
        lines = drain_ring(self.shm)
        if lines:
            self.leftovers.append({"when": when, "lines": lines})

    # ---- flightctl in the guest ----
    def start_fc(self, tag: str, args: str = "-n 200", root: bool = False) -> None:
        user = "" if root else f"-u {USER_ID} -g {GROUP_ID} "
        extra = f" {self.fc_opts}" if self.fc_opts else ""
        command = f"(./flightctl {user}{args}{extra} -v 2>/tmp/fc-{tag}.err; echo FC-{tag}-EXIT=$?) &"
        self.instances[tag] = {"command": command, "mark": self.console.size(), "exit_status": None}
        self.sh(command)

    def fly(self, tag: str, args: str = "-n 200", root: bool = False) -> Record:
        """Start flightctl and return its START record from the simulator's log ({} if none came)."""
        assert self.sim is not None
        mark = self.sim.mark()
        self.start_fc(tag, args, root)
        start = self.sim.wait_event("START", 20.0, mark)
        self.instances[tag]["start_record"] = start
        return start

    def wait_exit(self, tag: str, timeout: float) -> int | None:
        entry = self.instances[tag]
        m = self.console.wait_for(rf"FC-{tag}-EXIT=(\d+)", entry["mark"], timeout)
        if m:
            entry["exit_status"] = int(m.group(1))
        return entry["exit_status"]

    def own_events(self, tag: str, timeout: float = 60.0) -> list[Record]:
        """What this instance printed itself (its -v output, kept in full)."""
        out, _ = self.sh(f"cat /tmp/fc-{tag}.err", timeout)
        self.instances[tag]["own_output"] = out.splitlines()
        return parse_events(out)

    def slay_fc(self, tag: str, signal_name: str = "", timeout: float = 20.0) -> int | None:
        option = f"-s {signal_name} " if signal_name else ""
        self.sh(f"slay -f {option}flightctl")
        status = self.wait_exit(tag, timeout)
        time.sleep(0.3)
        return status

    def flightctl_pids(self) -> tuple[list[int], str]:
        out, _ = self.sh("pidin arg")
        return pids_of(out, "flightctl"), "\n".join(key_lines(out, "flightctl"))

    def inject(self, fault: str, fault_id: int, a: int | None = None, b: int | None = None) -> tuple[Record, str]:
        command = f"./seu-inject once -f {fault} -i {fault_id}"
        command += "" if a is None else f" -a {a}"
        command += "" if b is None else f" -b {b}"
        out, status = self.sh(command)
        result = last_event(out, "seu-inject", "FAULT_SENT")
        return result, f"$ {command}\n{out}\n[exit status {status}]"

    def armed(self, mark: int, timeout: float = 15.0) -> Record:
        assert self.sim is not None
        return self.sim.wait(lambda r: r.get("src") == "esc" and r.get("event") == "MODE"
                             and r.get("to") == "GUEST", timeout, mark)


def lines_of(records: list[Record], *events: str) -> list[str]:
    return [json.dumps(r, separators=(",", ":")) for r in records if r.get("event") in events]


def run_steps(r: Fc) -> None:
    c = r.console
    if c.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
        raise RuntimeError("the guest did not finish its start-up")
    c.send("\n")
    time.sleep(1.0)
    r.guest["uname"] = r.sh("uname -a")[0]
    r.sh("cd /system/bin")
    r.guest["files"] = r.sh("ls -l /system/lib/libham.so.2 flightctl seu-inject")[0]

    # Set-up: the watchdog driver (never armed) and the bridge driver for the test user's group.
    mark = c.size()
    r.sh("./wdt-i6300esb -v &")
    c.wait_for(r'"src":"wdt-i6300esb","event":"boot_cause"[^\n]*\}', mark, 15.0)
    r.sh(f"./devp-ivshmem -v -g {GROUP_ID} &")
    c.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
    time.sleep(0.3)
    status_out, _ = r.sh("./wdtctl status")
    r.guest["setup"] = c.text(mark)
    r.guest["devices"] = r.sh("ls -l /dev/wdt0 /dev/tether0")[0]
    r.guest["wdt_status_at_start"] = status_out

    if r.only is None:
        run_steps_1_to_3(r)
    run_steps_4_onward(r)


def run_steps_1_to_3(r: Fc) -> None:
    # 1
    out_p, rc_p = r.sh("./flightctl -P 0")
    out_h, rc_h = r.sh("./flightctl -H -h 999")
    r.step("1", {"flightctl_P_0_exits_2": rc_p == "2", "flightctl_H_h_999_exits_2": rc_h == "2"},
           [f"-P 0: exit {rc_p}", f"-H -h 999: exit {rc_h}"], {"P_0": out_p, "H_h_999": out_h})

    # 2
    sim = r.new_sim("s2")
    r.fly("2", "-n 5")
    status = r.wait_exit("2", 40.0)
    time.sleep(0.7)
    r.own_events("2")
    host = list(sim.records())
    r.end_sim()
    r.step("2", check_step2(host), lines_of(host, "LEAST_PRIV", "START"),
           {"own_output": r.instances["2"]["own_output"],
            "host_log_flightctl_records": [x for x in host if x.get("src") == "flightctl"]}, exit_status=status)

    # 3
    sim = r.new_sim("s3")
    r.fly("3", "-n 5", root=True)
    status = r.wait_exit("3", 40.0)
    time.sleep(0.7)
    r.own_events("3")
    host = list(sim.records())
    wdt_out, _ = r.sh("./wdtctl status")
    r.end_sim()
    r.step("3", check_step3(host, last_event(wdt_out, "wdtctl", "status")),
           lines_of(host, "LEAST_PRIV", "START") + key_lines(wdt_out, '"event":"status"'),
           {"own_output": r.instances["3"]["own_output"], "wdtctl_status": wdt_out}, exit_status=status)


def run_steps_4_onward(r: Fc) -> None:
    # 4 and 5 share one flight
    sim = r.new_sim("s4", seconds=45)
    mark = sim.mark()
    start = r.fly("4", "-n 60")
    arm = r.armed(mark)
    t_start = start.get("t_mono_ns", time.monotonic_ns())
    sleep_until(t_start + 15_000_000_000)
    snapshot, _ = r.sh("pidin -P flightctl")
    args_snapshot, _ = r.sh("pidin arg")
    try:
        sim.proc.wait(timeout=90)  # the simulator ends by itself
    except subprocess.TimeoutExpired:
        pass
    summary = json.loads(sim.json_path.read_text(encoding="utf-8")) if sim.json_path.exists() else {}
    host = list(sim.records())
    status = r.wait_exit("4", 60.0)
    time.sleep(0.5)
    with_features = "-F" in r.fc_opts.split()  # one FEATURES line per 10 ms: about 1.3 MB over the serial line
    own = r.own_events("4", 900.0 if with_features else 60.0)
    traj = sim.traj()
    frames: Record = {}  # FC-02a: both frame measures come from this run's own step trace
    if sim.step_trace_path.exists():
        try:
            trace_meta, trace_cols = amf.read_trace(sim.step_trace_path)
            frames = step4_frame_measures(trace_meta, trace_cols)
        except (OSError, ValueError, KeyError) as err:
            frames = {"error": repr(err)}
    r.end_sim()
    exit_event = first([e for e in own if e.get("event") == "EXIT"])
    checks4, info4 = check_step4(summary, start, arm, exit_event, frames)
    info4["step_trace_agrees_with_the_simulator_summary"] = (
        ((frames.get("esc_missed_frames_at_least_2_ms_reported_no_limit") or {}).get("missed")
         == summary.get("missed_frames")) if frames and "error" not in frames else None)
    settled = [distance_m(x["qpos"]) for x in traj if x["t_mono_ns"] >= t_start + 10_000_000_000]
    reported = {"max_stale_ms_host_esc": summary.get("max_stale_ms"), "stale_episodes": stale_episodes(own),
                "largest_distance_from_10_s_after_START_m": round(max(settled), 4) if settled else None,
                "esc_staleness_timeout_ms_of_the_simulator": summary.get("esc_stale_ms"),
                "flightctl_START_parameters": {k: start.get(k) for k in (
                    "sched", "prio", "low_prio", "budget_us", "repl_us", "max_repl", "cpu_win_ms", "cpu_thr")},
                "missed_frames_analysis": frames.get("analysis")}
    outputs4: dict[str, Any] = {"sim_summary": summary, "own_output": r.instances["4"]["own_output"],
                                "host_log_flightctl_records": [x for x in thin(host) if x.get("src") == "flightctl"]}
    r.step4_stalls.extend({"in": "step 4, the ESC (the simulator ends while flightctl still runs)", **s}
                          for s in find_stalls(host, [], esc_gaps=True)
                          if s["source"] == "ESC_longest_gap_between_answers")
    feature_lines = [ln for ln in r.instances["4"]["own_output"] if '"event":"FEATURES"' in ln]
    if feature_lines:
        reported["features"] = features_summary(own)
        r.step4_stalls.extend({"in": "step 4, flightctl's FEATURES events", **s} for s in find_stalls([], own))
        full = r.raw_dir / "fc-i4-own-output.txt"
        full.write_text("\n".join(r.instances["4"]["own_output"]) + "\n", encoding="utf-8")
        feat_file = r.raw_dir / "fc-i4-features.jsonl"
        feat_file.write_text("\n".join(feature_lines) + "\n", encoding="utf-8")
        r.instances["4"]["own_output"][:] = [ln for ln in r.instances["4"]["own_output"]
                                              if '"event":"FEATURES"' not in ln]  # same list as outputs4's
        outputs4["features_lines_left_out_of_this_json"] = len(feature_lines)
        outputs4["complete_files"] = {"own_output": rel(full), "features": rel(feat_file),
                                      "host_log": rel(sim.log_path)}
    ok4 = r.record("4", STEP_TITLES["4"], checks4,
                   lines_of(host, "START", "MODE") + lines_of(own, "EXIT", "DATA_STALE", "DATA_RESUMED")
                   + [json.dumps({k: summary.get(k) for k in ("final_pos", "final_tilt_deg", "esc_mode",
                                  "unsafe_cmds", "safe_entries", "missed_frames", "steps", "max_stale_ms",
                                  "evring_bad_json", "evring_resyncs", "fresh_cmds", "host_overruns")})],
                   outputs4, measured=info4, reported=reported, exit_status=status)
    threads = pidin_threads(snapshot)
    by_tid = {tid: list(v) for (_, tid), v in threads.items()}
    ok5 = r.record("5", STEP_TITLES["5"], check_step5(threads), key_lines(snapshot, "flightctl"),
                   {"pidin_P_flightctl": snapshot, "pidin_arg": "\n".join(key_lines(args_snapshot, "flightctl"))},
                   measured={"control_thread_prio_policy": by_tid.get(1), "fault_thread_prio_policy": by_tid.get(2)})
    if not (ok4 and ok5):
        raise StepFailed("step 4 or 5 failed")
    if r.only is not None:
        return

    # 6 and 7 share one flight
    sim = r.new_sim("s6")
    mark = sim.mark()
    r.fly("6")
    r.armed(mark)
    time.sleep(8.0)
    before = sim.stats()
    results, texts = [], []
    for fault_id, fault, a, b in INVALID_MESSAGES:
        result, text = r.inject(fault, fault_id, a, b)
        results.append(result)
        texts.append(text)
    time.sleep(2.0)
    after = sim.stats()
    own = r.own_events("6")
    host = list(sim.records())
    ids = [m[0] for m in INVALID_MESSAGES]
    rx = [e for e in host + own if e.get("event") == "FAULT_RX" and e.get("fault_id") in ids]
    r.step("6", {
        "all_three_return_ok_false_errno_22": len(results) == 3 and all(
            x.get("ok") is False and x.get("errno") == 22 for x in results),
        "no_FAULT_RX_for_them": not rx,
        "esc_still_GUEST_and_no_safe_entry": after.get("mode") == "GUEST" and after.get("safe_entries") == 0,
        "new_commands_keep_arriving": after.get("fresh_cmds", 0) > before.get("fresh_cmds", 0),
    }, [json.dumps(x) for x in results] + [f"fresh_cmds {before.get('fresh_cmds')} -> {after.get('fresh_cmds')}, "
        f"mode {after.get('mode')}, safe_entries {after.get('safe_entries')}"],
        {"seu_inject": "\n".join(texts)}, stats_before=before, stats_after=after)

    # 7
    mark = sim.mark()
    result, text = r.inject("overrun", 10, 3000, 1500)
    end_rec = sim.wait_event("FAULT_OVERRUN_END", 12.0, mark)
    if end_rec:
        sim.wait_event("BUDGET_OK", 4.0, mark)
    time.sleep(1.5)
    pids, pid_lines = r.flightctl_pids()
    own = r.own_events("6")
    host = list(sim.records())[mark:]
    checks7, info7 = check_step7(host, len(pids) == 1 and r.wait_exit("6", 0.2) is None)
    begin = first(fc(host, "FAULT_OVERRUN_BEGIN", fault_id=10))
    traj = sim.traj()
    during = [distance_m(x["qpos"]) for x in traj
              if begin and end_rec and begin["t_mono_ns"] <= x["t_mono_ns"] <= end_rec["t_mono_ns"]]
    info7["largest_distance_from_reference_during_overrun_m"] = round(max(during), 4) if during else None
    info7["stats_after"] = sim.stats()
    r.step("7", checks7, lines_of(host, "FAULT_RX", "FAULT_OVERRUN_BEGIN", "BUDGET_BLOWN", "FAULT_OVERRUN_END",
                                  "BUDGET_OK", "DATA_STALE", "DATA_RESUMED"),
           {"seu_inject": text, "pidin_arg": pid_lines, "own_output": r.instances["6"]["own_output"]},
           measured=info7, injection=result)
    r.slay_fc("6")
    r.own_events("6")
    r.end_sim()

    run_step8(r)

    # 9 and 10 share one simulator
    sim = r.new_sim("s9")
    mark = sim.mark()
    r.fly("9")
    r.armed(mark)
    time.sleep(3.0)
    mark = sim.mark()
    result, text = r.inject("crash", 30)
    status = r.wait_exit("9", 30.0)
    time.sleep(0.7)
    own = r.own_events("9")
    host = list(sim.records())[mark:]
    r.step("9", check_step9(result, host, status),
           [json.dumps(result)] + lines_of(host, "FAULT_RX", "FAULT_CRASH") + [f"exit status {status}"],
           {"seu_inject": text, "own_output": r.instances["9"]["own_output"]}, exit_status=status)

    r.fly("10")
    flying = sim.wait_new_commands(5.0)
    time.sleep(3.0)
    mark = sim.mark()
    result, text = r.inject("hang", 40)
    hang = sim.wait_event("FAULT_HANG", 5.0, mark)
    t_hang = hang.get("t_mono_ns", time.monotonic_ns())
    sleep_until(t_hang + 2_300_000_000)
    pids, pid_lines = r.flightctl_pids()
    a, b = stats_after(sim.records(), t_hang + 100_000_000), stats_after(sim.records(), t_hang + 2_000_000_000)
    checks10 = check_step10(result, hang, a, b, len(pids) == 1 and r.wait_exit("10", 0.2) is None)
    killed = r.slay_fc("10", "SIGKILL")
    own = r.own_events("10")
    host = list(sim.records())[mark:]
    r.step("10", checks10, [json.dumps(result)] + lines_of(host, "FAULT_RX", "FAULT_HANG")
           + [f"fresh_cmds {a.get('fresh_cmds')} (hang + 0.1 s) and {b.get('fresh_cmds')} (hang + 2 s)"]
           + pid_lines.splitlines(),
           {"seu_inject": text, "own_output": r.instances["10"]["own_output"]},
           was_flying_before=flying, exit_status_after_the_runner_killed_it=killed, stats_a=a, stats_b=b,
           safe_entries_after=sim.stats().get("safe_entries"))
    r.end_sim()

    run_step11(r)


def run_step8(r: Fc) -> None:
    sim = r.new_sim("s8")
    mark = sim.mark()
    r.fly("8a")
    r.armed(mark)
    time.sleep(5.0)

    checks: dict[str, bool] = {}
    keys: list[str] = []
    outputs: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    tags = ("8a", "8b", "8c")

    def fail_now() -> bool:
        return not all(checks.values())

    for i, (fault_id, bit, check) in enumerate(((20, 62, 1), (21, 1982, 2))):
        tag, again = tags[i], tags[i + 1]
        mark = sim.mark()
        result, text = r.inject("seu", fault_id, bit)
        status = r.wait_exit(tag, 30.0)
        time.sleep(0.7)
        r.own_events(tag)
        host = list(sim.records())[mark:]
        checks.update(check_seu(host, fault_id, bit, check, status))
        keys += [json.dumps(result)] + lines_of(host, "FAULT_RX", "SEU_FLIP", "SEU_DETECTED") \
            + [f"bit {bit}: exit status {status}"]
        outputs[f"bit_{bit}"] = {"seu_inject": text, "own_output": r.instances[tag]["own_output"]}
        if fail_now():
            break
        fresh_before = sim.stats().get("fresh_cmds", 0)
        start = r.fly(again)
        t_again = start.get("t_mono_ns", time.monotonic_ns())
        sleep_until(t_again + 11_500_000_000)  # the trajectory is flushed once a second
        row = row_at(sim.traj(), t_again + 10_000_000_000)
        fresh_after = sim.stats().get("fresh_cmds", 0)
        checks.update(check_flies_again(row, fresh_before, fresh_after, f"after_bit_{bit}"))
        away = round(distance_m(row["qpos"]), 4) if row else None
        extra[f"after_bit_{bit}"] = {"distance_m_10_s_after_START": away, "fresh_cmds": [fresh_before, fresh_after],
                                     "qpos": row.get("qpos")}
        keys.append(f"restarted after bit {bit}: {away} m from the reference 10 s after START, "
                    f"fresh_cmds {fresh_before} -> {fresh_after}")
        if fail_now():
            break

    if not fail_now():  # reported only: the lowest bit of integ[0]
        mark = sim.mark()
        result, text = r.inject("seu", 22, 1600)
        found = sim.wait_event("SEU_DETECTED", 3.0, mark, fault_id=22)
        status = r.wait_exit("8c", 5.0 if found else 0.2)
        if status is None:
            r.slay_fc("8c")
        own = r.own_events("8c")
        host = list(sim.records())[mark:]
        extra["reported_only_bit_1600"] = {"seu_inject": result, "detected": bool(found),
                                           "check": found.get("check"), "ended_by_itself_status": status}
        keys += lines_of(host, "FAULT_RX", "SEU_FLIP", "SEU_DETECTED") + [f"bit 1600 detected: {bool(found)}"]
        outputs["bit_1600"] = {"seu_inject": text, "own_output": r.instances["8c"]["own_output"]}
    r.end_sim()
    r.step("8", checks, keys, outputs, **extra)


def run_step11(r: Fc) -> None:
    sim = r.new_sim("s11")
    mark = sim.mark()
    r.fly("11a")
    r.armed(mark)
    time.sleep(3.0)
    mark = sim.mark()
    t_stop = time.monotonic_ns()
    status = r.slay_fc("11a")
    time.sleep(0.5)
    own = r.own_events("11a")
    exit_event = first([e for e in own if e.get("event") == "EXIT"])
    checks = check_step11a(status, exit_event)
    keys = lines_of(own, "EXIT") + [f"(a) exit status {status}"]
    outputs: dict[str, Any] = {"a_own_output": r.instances["11a"]["own_output"],
                               "a_host_log": lines_of(list(sim.records())[mark:], "EXIT")}
    extra: dict[str, Any] = {"a_exit_event": exit_event}

    if all(checks.values()):
        start = r.fly("11b")
        r.extra_windows.setdefault("s11", []).append(  # PAUSE-01: the runner's own stop and restart is not a guest pause
            (t_stop - 50_000_000, start.get("t_mono_ns", time.monotonic_ns()) + 1_000_000_000,
             "step 11 (a): the runner stopped flightctl with SIGTERM and started a new one"))
        flying = sim.wait_new_commands(5.0)
        time.sleep(3.0)
        mark = sim.mark()
        console_mark = r.console.size()
        t_kill = time.monotonic_ns()
        r.sh("slay -f -s SIGKILL devp-ivshmem")
        sleep_until(t_kill + 1_000_000_000)
        gone = r.sh("ls /dev/tether0")[0]
        t_restart = time.monotonic_ns()
        r.sh(f"./devp-ivshmem -v -g {GROUP_ID} &")
        resumed_rec = sim.wait_event("DATA_RESUMED", 8.0, mark)
        r.extra_windows.setdefault("s11", []).append(
            (t_kill - 50_000_000, resumed_rec.get("t_mono_ns", t_restart + 10_000_000_000) + 1_000_000_000,
             "step 11 (b): devp-ivshmem killed and restarted 1 s later"))
        time.sleep(1.5)
        commands_again = sim.wait_new_commands(5.0)
        pids, pid_lines = r.flightctl_pids()
        own = r.own_events("11b")
        host = list(sim.records())[mark:]
        checks_b, info_b = check_step11b(own, host, t_restart, start.get("pid"), pids)
        checks.update(checks_b)
        info_b.update({"was_flying_before": flying, "new_commands_after_the_restart": commands_again,
                       "devp_down_before_restart_s_host": round((t_restart - t_kill) / 1e9, 3),
                       "stats_after": sim.stats()})
        keys += lines_of(own, "DEVP_ERROR", "DATA_STALE", "DATA_RESUMED") + pid_lines.splitlines() \
            + [f"restart -> DATA_RESUMED {info_b['restart_to_DATA_RESUMED_s_host']} s (host)"]
        r.slay_fc("11b")
        r.own_events("11b")
        outputs.update({"b_own_output": r.instances["11b"]["own_output"], "b_pidin_arg": pid_lines,
                        "b_dev_tether0_while_down": gone, "b_console": r.console.text(console_mark),
                        "b_host_log": lines_of(host, "DATA_STALE", "DATA_RESUMED", "DEVP_ERROR", "HOST_RESTART")})
        extra["b"] = info_b
    r.end_sim()
    r.step("11", checks, keys, outputs, **extra)


def write_json(result: Record, out_path: Path) -> None:
    text = json.dumps(result, indent=2)
    for private, public in ((str(REPO), "<repo>"), (str(Path.home()), "~")):  # no local paths or user name
        text = text.replace(private, public)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n", encoding="utf-8")


def leave_features_out(r: Fc, raw_dir: Path) -> None:
    """Keep the per-10 ms FEATURES lines complete in raw files, and out of the JSON (a count stays)."""
    for tag, entry in r.instances.items():
        lines = entry.get("own_output", [])
        n = sum('"event":"FEATURES"' in ln for ln in lines)
        if n:
            full = raw_dir / f"fc-i{tag}-own-output.txt"
            full.write_text("\n".join(lines) + "\n", encoding="utf-8")
            lines[:] = [ln for ln in lines if '"event":"FEATURES"' not in ln]
            entry["features_lines_left_out_of_this_json"] = n
            entry["complete_own_output"] = rel(full)
    for leftover in r.leftovers:
        n = sum('"event":"FEATURES"' in ln for ln in leftover["lines"])
        if n:
            leftover["lines"] = [ln for ln in leftover["lines"] if '"event":"FEATURES"' not in ln]
            leftover["features_lines_left_out_of_this_json"] = n  # the same events are in the -v output


IMAGE_FILES = ("ifs.bin", "disk-qemu", "disk-qemu.vmdk")  # what scripts/qemu-base.args boots from output/


def fresh_image(image: Path, fresh: Path) -> None:
    """A clean copy of the image, so that what one boot writes to the disk is not there at the next."""
    shutil.rmtree(fresh, ignore_errors=True)
    (fresh / "output").mkdir(parents=True)
    for name in IMAGE_FILES:
        shutil.copyfile(image / "output" / name, fresh / "output" / name)
    if (image / "qemu-base.args").is_file():
        shutil.copyfile(image / "qemu-base.args", fresh / "qemu-base.args")


def execute(args: argparse.Namespace, raw_dir: Path, only: set[str] | None, fc_opts: str,
            image_dir: Path | None = None) -> Record:
    """One boot of the guest: the selected steps, QEMU shut down, and the result record (not yet written)."""
    import mujoco  # the simulator needs it; fail before booting if this Python does not have it

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)
    raw_dir.mkdir(parents=True, exist_ok=True)

    def git(*cmd: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *cmd], capture_output=True, text=True).stdout.strip()

    code = {"commit": git("rev-parse", "--short", "HEAD"),
            "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "apps", "drivers", "include",
                                                  "tools", "scripts", "host"),
            **{"sha256_" + p.name: sha256(p) for p in (
                REPO / "apps" / "flightctl" / "flightctl", REPO / "apps" / "seu-inject" / "seu-inject",
                REPO / "drivers" / "devp-ivshmem" / "devp-ivshmem",
                REPO / "drivers" / "wdt-i6300esb" / "wdt-i6300esb")},
            # the runner and the controller source as they were run (the tree is committed after the run)
            **{"sha256_source_" + p.name: sha256(p) for p in (
                Path(__file__).resolve(), REPO / "apps" / "flightctl" / "flightctl_qnx.c")},
            "image_sha256": {n: sha256((image_dir or Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image")))
                                       / "output" / n) for n in IMAGE_FILES}}
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    if image_dir is not None:
        env["TETHER_IMAGE_DIR"] = str(image_dir)
    started_utc = dt.datetime.now(dt.timezone.utc)
    t0_wall, t0_mono = time.time(), time.monotonic()
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = TimedConsole(proc)
    qmp = Qmp(args.qmp)
    r = Fc(console, qmp, args.boot_timeout, args.shm, raw_dir, only, fc_opts)

    aborted = None
    wdt_at_end = ""
    try:
        run_steps(r)
    except StepFailed as err:
        aborted = f"stopped: {err}"
        print(aborted)
    except Exception as err:  # noqa: BLE001  keep the evidence gathered so far, whatever went wrong
        aborted = "harness error: " + repr(err)
        print("aborted:", aborted)
        import traceback
        traceback.print_exc()
    finally:
        try:
            r.end_sim()
            wdt_at_end = r.sh("./wdtctl status", 15.0)[0]
        except Exception as err:  # noqa: BLE001
            print("clean-up:", repr(err))
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / "fc-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
        with (raw_dir / "fc-qemu-qmp.jsonl").open("w", encoding="utf-8") as log:
            for e in qmp.events:
                log.write(json.dumps({"src": "qmp", "event": e["event"], "data": e["data"], "qemu_ts": e["qemu_ts"]}) + "\n")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    order = [str(n) for n in range(1, 12)]
    for n in order:
        if n not in r.steps:
            why = "not selected (--steps " + ",".join(sorted(only)) + ")" if only is not None \
                else (aborted or "not reached")
            r.steps[n] = {"title": STEP_TITLES[n], "result": "not run", "why": why}
    for entry in r.instances.values():
        entry.pop("mark", None)
    leave_features_out(r, raw_dir)
    episodes = [{"instance": tag, **ep} for tag, entry in r.instances.items()
                for ep in stale_episodes(parse_events("\n".join(entry.get("own_output", []))))]
    seen_by_sim = {(x.get("t_guest_ns")) for s in r.sims.values() for x in s["flightctl_records"]
                   if x.get("event") == "DATA_STALE"}
    for ep in episodes:
        ep["DATA_STALE_read_by_a_simulator"] = ep["stale_t_guest_ns"] in seen_by_sim
    passed = sum(r.steps[n]["result"] == "pass" for n in order)
    wanted = 11 if only is None else len(only)
    unexpected = [e for e in qmp.events if e["event"] in ("RESET", "WATCHDOG", "GUEST_PANICKED")]
    stalls = [{"in": f"simulator {name}", **s} for name, entry in r.sims.items()
              for s in entry.get("vm_stalls_over_100_ms", [])]
    stalls += r.step4_stalls
    gaps = [{"in": f"simulator {name}", **g} for name, entry in r.sims.items()
            for g in entry.get("command_gaps_of_5_or_more_host_steps", [])]
    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "mujoco_version": mujoco.__version__,
        "guest_uname": r.guest.get("uname", ""),
        "code": code,
        "transport": "ivshmem-plain, polling; host/sim/sim_bridge.py at 500 Hz (--publish-every 2)",
        "pass_rules": "docs/decisions.md FC-02, with step 4's frame rule as changed by FC-02a; PAUSE-01 and EVID-02 "
                      "for the gap list and the stall flags; how they are measured: module docstring of "
                      "apps/flightctl/test/run_fc_qemu.py",
        "timing_note": "QEMU/KVM nested in WSL2; one boot, one run, comparisons only; host times are the "
                       "simulator's monotonic clock, 'guest' times are QNX CLOCK_MONOTONIC; they are not mixed",
        "run": {"started_utc": started_utc.isoformat(timespec="seconds"),
                "ended_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "wall_clock_s": round(time.time() - t0_wall, 1), "monotonic_s": round(time.monotonic() - t0_mono, 1)},
        "passed": f"{passed} of 11" if only is None
                  else f"{passed} of {wanted} selected steps ({','.join(sorted(only))})",
        "summary": {n: r.steps[n]["result"] for n in order},
        "aborted": aborted,
        "data_stale_episodes": episodes,
        "vm_stalls_over_100_ms": stalls,
        "command_gaps_of_5_or_more_host_steps": gaps,
        "command_gap_counts": {label: sum(g["label"] == label for g in gaps) for label in ("fault_gap", "guest_pause")},
        "esc_missed_frames_at_least_2_ms_step_4_reported_no_limit":
            (r.steps.get("4", {}).get("measured") or {}).get("frame_rule_FC_02a", {}).get(
                "esc_missed_frames_at_least_2_ms_reported_no_limit"),
        "setup": {k: r.guest.get(k, "") for k in ("files", "setup", "devices", "wdt_status_at_start")},
        "watchdog_status_at_end": wdt_at_end,
        "steps": {n: r.steps[n] for n in order},
        "instances": r.instances,
        "simulators": r.sims,
        "event_ring_read_by_the_runner": r.leftovers,
        "qmp_events": [{"event": e["event"], "data": e["data"]} for e in qmp.events],
        "qmp_watcher": dict(qmp.state),
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    if only is not None or fc_opts:
        result["steps_selected"] = sorted(only) if only is not None else "all"
        result["flightctl_extra_options"] = fc_opts
    result["pass"] = (aborted is None and bool(qmp.state["connected"]) and not unexpected and passed == wanted)
    return result


def proof_entry(fc_opts: str, result: Record) -> Record:
    """One proof run: the numbers SCHED-06 asks for, and the whole run record next to them."""
    s4, s5 = result["steps"]["4"], result["steps"]["5"]
    measured = s4.get("measured") or {}
    exit_event = first(fc(parse_events("\n".join(((s4.get("outputs") or {}).get("own_output")) or [])), "EXIT"))
    return {
        "options": fc_opts,
        "flightctl_command": (result["instances"].get("4") or {}).get("command"),
        "step_4": s4.get("result"),
        "step_4_checks": s4.get("checks"),
        "step_4_failed_checks": [k for k, v in (s4.get("checks") or {}).items() if not v],
        "step_5": s5.get("result"),
        "step_5_checks": s5.get("checks"),
        "step_5_failed_checks": [k for k, v in (s5.get("checks") or {}).items() if not v],
        "missed_frames": {"missed": measured.get("missed_frames"),
                          "steps_after_arming": measured.get("steps_after_arming"),
                          "percent": measured.get("missed_percent")},
        "features": (s4.get("reported") or {}).get("features") or {"windows": 0},
        "step_trace_file": (result["simulators"].get("s4") or {}).get("step_trace_file"),
        "pidin_lines": s5.get("key_lines"),
        "pidin_control_thread_prio_policy": (s5.get("measured") or {}).get("control_thread_prio_policy"),
        "exit_events_dropped": exit_event.get("events_dropped"),
        "vm_stalls_over_100_ms": result.get("vm_stalls_over_100_ms"),
        "started_utc": result["run"]["started_utc"], "ended_utc": result["run"]["ended_utc"],
        "aborted": result["aborted"],
        "qmp_events": result["qmp_events"],
        "run_result": result,
    }


def sched_proof(args: argparse.Namespace, out_path: Path) -> int:
    started_utc = dt.datetime.now(dt.timezone.utc)
    t0 = time.time()
    runs: dict[str, Record] = {}
    first_result: Record = {}
    image = Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image"))
    fresh = REPO / "build" / "image-sched-proof"
    image_sha256 = {n: sha256(image / "output" / n) for n in IMAGE_FILES}
    chosen = [(run_id, t) for run_id, t in PROOF_RUNS if run_id in args.proof_runs]
    for run_id, template in chosen:
        fc_opts = template.format(p2=args.p2_max_repl)
        print(f"== {run_id}: flightctl {fc_opts}", flush=True)
        fresh_image(image, fresh)  # every run boots a clean copy of the disk
        result = execute(args, Path(args.raw_dir) / f"sched-proof-{run_id}", {"4", "5"}, fc_opts, fresh)
        first_result = first_result or result
        runs[run_id] = proof_entry(fc_opts, result)
        e = runs[run_id]
        f = e["features"]
        print(f"{run_id}: step 4 {e['step_4']}, step 5 {e['step_5']}, pidin control thread "
              f"{e['pidin_control_thread_prio_policy']}, low-prio {f.get('low_prio_percent')} % of "
              f"{f.get('passes')} passes, cpu_permille p99 {(f.get('cpu_permille') or {}).get('p99')}, "
              f"missed_frames {e['missed_frames']['percent']} %, stalls {len(e['vm_stalls_over_100_ms'] or [])}",
              flush=True)
        time.sleep(2.0)
    shutil.rmtree(fresh, ignore_errors=True)
    feats = {run_id: e["features"] for run_id, e in runs.items()}
    if len(runs) == len(PROOF_RUNS):
        verdict = sched_verdict(feats)
        verdict["if_only_windows_with_frames_were_counted"] = sched_verdict(feats, True)
    else:  # a subset (--proof-runs): the four rules need all four runs, so there is no verdict
        verdict = {"verdict": "not computed", "why": "only " + ",".join(runs) + " were run (--proof-runs)"}
    doc: Record = {
        "label": args.label,
        "decision": "docs/decisions.md SCHED-06 (the proof runs and the rules, fixed before the run); stalls over "
                    "100 ms are flagged and never excluded (EVID-02)",
        "qemu_version": first_result.get("qemu_version"), "sdp_version": args.sdp_version,
        "mujoco_version": first_result.get("mujoco_version"), "guest_uname": first_result.get("guest_uname"),
        "code": first_result.get("code"),
        "image_sha256": image_sha256,
        "timing_note": "QEMU/KVM nested in WSL2; each run is one fresh boot from a clean copy of the disk; "
                       "comparisons only; host and guest times are not mixed",
        "sporadic_limit": SPORADIC_LIMIT,
        "how_summarised": "module docstring of apps/flightctl/test/run_fc_qemu.py",
        "run": {"started_utc": started_utc.isoformat(timespec="seconds"),
                "ended_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "wall_clock_s": round(time.time() - t0, 1)},
        "verdict": verdict,
        "runs": runs,
    }
    write_json(doc, out_path)
    print("verdict:", verdict["verdict"], json.dumps(verdict.get("four_numbers", {})))
    print("rules:", json.dumps(verdict.get("rules", {})))
    print("wrote", rel(out_path))
    complete = all(e["features"].get("windows", 0) > 0 and not str(e["aborted"] or "").startswith("harness")
                   for e in runs.values())
    return 0 if complete else 1


def parse_steps(text: str) -> set[str] | None:
    if text in ("", "all"):
        return None
    chosen = {s for s in text.replace(" ", ",").split(",") if s}
    if chosen != {"4", "5"}:
        raise SystemExit("--steps supports only 'all' (the default) or '4,5'")
    return chosen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-fc.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-fc")
    ap.add_argument("--json", default=None,
                    help="result file (default results/fc-qemu.json, or results/fc-sched-proof.json)")
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="transcripts and logs (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    ap.add_argument("--steps", default="all", help="'all' (default) or '4,5'")
    ap.add_argument("--fc-opts", default="", help='appended to every flightctl instance the steps start, e.g. "-F -M 32"')
    ap.add_argument("--sched-proof", action="store_true", help="the four SCHED-06 proof runs P1 to P4")
    ap.add_argument("--p2-max-repl", type=int, default=32, help="P2's -M (default 32)")
    ap.add_argument("--proof-runs", default="P1,P2,P3,P4",
                    help="with --sched-proof: which of the runs to boot, e.g. P2,P4 (then there is no verdict)")
    ap.add_argument("--sim-step-trace", action="store_true",
                    help="every simulator also writes its per-step trace (raw dir, git-ignored); see "
                         "apps/flightctl/test/analyze_missed_frames.py")
    args = ap.parse_args(argv)
    global SIM_STEP_TRACE
    SIM_STEP_TRACE = args.sim_step_trace
    only = parse_steps(args.steps)
    args.proof_runs = [p for p in args.proof_runs.replace(" ", ",").split(",") if p]
    unknown = [p for p in args.proof_runs if p not in dict(PROOF_RUNS)]
    if unknown or not args.proof_runs:
        ap.error(f"--proof-runs takes some of P1,P2,P3,P4 (got {unknown or 'none'})")
    if not re.fullmatch(r"[-A-Za-z0-9 ._,:=]*", args.fc_opts):
        ap.error("--fc-opts may only contain letters, digits, spaces and - . _ , : =")
    if args.sched_proof and (only is not None or args.fc_opts):
        ap.error("--sched-proof sets the steps and the options itself")

    out_path = Path(args.json) if args.json else REPO / "results" / (
        "fc-sched-proof.json" if args.sched_proof else "fc-qemu.json")
    if out_path.exists():
        print(f"{out_path.name} exists already; move it away or pass --json (a recorded run is not overwritten)")
        return 2
    import mujoco  # noqa: F401  fail before booting if this Python does not have it
    if args.sched_proof:
        return sched_proof(args, out_path)

    image = Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image"))
    fresh = REPO / "build" / "image-fc02"
    fresh_image(image, fresh)  # one boot from a clean copy of the disk, as the KH-01 runner does
    try:
        result = execute(args, Path(args.raw_dir), only, args.fc_opts, fresh)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    write_json(result, out_path)
    print("summary:", result["summary"])
    print("passed:", result["passed"], "| pass:", result["pass"],
          "| qmp events:", [e["event"] for e in result["qmp_events"]])
    print("DATA_STALE episodes:", json.dumps(result["data_stale_episodes"]))
    print("VM stalls over 100 ms:", json.dumps(result["vm_stalls_over_100_ms"]))
    print("wrote", rel(out_path))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
