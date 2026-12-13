#!/usr/bin/env python3
"""Run the seeded CAMP-01 fault campaign on the DEMO-01 QNX image."""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "demo"))
import run_demo_qemu as demo

kh = demo.kh
Record = dict[str, Any]
OLD_KINDS = ("crash", "hang", "overrun", "stall")  # CAMP-01, the default equal mix
TIERS = {"crash": 1, "hang": 2, "overrun": 2, "stall": 3, "creep-overrun": 2, "creep-stall": 3}
STALLS = ("stall", "creep-stall")
RAMP_MS = (2000, 6000)  # SOFIE-04: a creep fault's ramp, drawn per fault
ENDPOINTS = ("detection", "reaction", "recovery")
FAULT_CODES = {"crash": 1, "hang": 2, "overrun": 3, "creep-overrun": 5}
LABEL = "QEMU/KVM nested in WSL2"
SEC = 1_000_000_000
MS = 1_000_000
SPACING = 5 * SEC
RETURN_LIMIT = 300 * SEC
GUEST_TIMEOUT = "guest did not return within 300 s (host)"


def parse_mix(text: str) -> dict[str, int]:
    """"crash=50,creep-stall=100" to counts, in the class order of TIERS."""
    counts: dict[str, int] = {}
    for part in text.split(","):
        kind, sep, count = part.strip().partition("=")
        if not sep or kind not in TIERS or kind in counts or not count.isdigit() or int(count) <= 0:
            raise ValueError("--mix takes class=count pairs, each class once: " + ", ".join(TIERS))
        counts[kind] = int(count)
    return {k: counts[k] for k in TIERS if k in counts}


def schedule(n: int, seed: int, mix: dict[str, int] | None = None) -> list[str]:
    if mix:
        if n != sum(mix.values()):
            raise ValueError("-n disagrees with --mix")
        kinds = [k for k, count in mix.items() for _ in range(count)]
    else:
        if n <= 0 or n % len(OLD_KINDS):
            raise ValueError("-n must be a positive multiple of four")
        kinds = list(OLD_KINDS) * (n // len(OLD_KINDS))
    random.Random(seed).shuffle(kinds)
    return kinds


def ramp_ms(kind: str, seed: int, fid: int) -> int:
    """The ramp of fault fid in the campaign with this seed; 0 for the classes without one."""
    return random.Random(f"ramp:{seed}:{fid}").randint(*RAMP_MS) if kind.startswith("creep") else 0


def fault_command(kind: str, fid: int, ramp: int = 0) -> str:
    if kind == "creep-stall":
        return (f"./seu-inject creep-stall -r {ramp} -d {demo.STALL_DURATION_MS} -i {fid}"
                " > /tmp/stall.out 2>&1 &")
    if kind == "creep-overrun":
        return f"./seu-inject once -f creep-overrun -a {ramp} -b 1500 -i {fid}"
    if kind == "stall":
        return f"./seu-inject stall -d {demo.STALL_DURATION_MS} -i {fid} > /tmp/stall.out 2>&1 &"
    args = " -a 3000 -b 1500" if kind == "overrun" else ""
    return f"./seu-inject once -f {kind}{args} -i {fid}"


def timeout_ns(kind: str) -> int:
    return (120 if kind in STALLS else 30) * SEC


def pose_sample(row: Record) -> Record:
    q = row["qpos"]
    return {"t_mono_ns": row["t_mono_ns"], "mode": row["mode"],
            "dist_m": demo.qpos_dist(q), "tilt_deg": demo.qpos_tilt_deg(q)}


def classify(kind: str, fid: int, command_ns: int, old_pid: int | None,
             events: list[Record], poses: list[Record], ramp: int = 0) -> Record:
    """Events are in simulator log order. Use only host monotonic read times for endpoints."""
    deadline = command_ns + timeout_ns(kind)
    window = demo.window_between(events, command_ns, deadline)
    bites = [e for e in kh.evs(events, "qmp", "WATCHDOG") if e["t_mono_ns"] >= command_ns]
    checks: dict[str, bool] = {}
    recovery: Record = {}
    safe: Record = {}
    reaction_status = "missing"
    if kind in STALLS:
        # A second bite starts a different recovery sequence.
        if len(bites) > 1 and bites[1] in window:
            window = window[:window.index(bites[1])]
        det = kh.first(kh.evs(window, "qmp", "WATCHDOG"))
        after_bite = kh.after(window, det) if det else []
        reset = kh.first(kh.evs(after_bite, "qmp", "RESET"))
        after_reset = kh.after(after_bite, reset) if reset else []
        boot = kh.first(kh.evs(after_reset, "kicker", "BOOT_CAUSE"))
        land = kh.first(kh.evs(after_bite, "esc", "MODE", to="LANDED"))
        arm = kh.first(kh.evs(kh.after(after_bite, land), "esc", "MODE", to="GUEST")) if land else {}
        # CAMP-01 times the serial write. The DEMO-01 STALL_BEGIN marker, when available,
        # corroborates the command ID without becoming a second detection origin.
        markers = kh.evs(window, "seu-inject", "STALL_BEGIN")
        if markers:
            checks["stall_command_id"] = markers[0].get("fault_id") == fid
        checks["reset_after_bite"] = bool(reset)
        safe = demo.qmp_safe_record(after_bite)
        # Apply limits before rounding milliseconds for display.
        # A creep stall bites after its ramp; the ramp's last part can already starve the kicker.
        low = 500 if kind == "creep-stall" else 800
        checks["bite_window_ns"] = bool(det) and (
            (ramp + low) * MS <= det["t_mono_ns"] - command_ns <= (ramp + 1500) * MS)
        checks["watchdog_safe_window_ns"] = bool(det and safe) and (
            0 <= safe["t_mono_ns"] - det["t_mono_ns"] <= 300 * MS)
        checks["watchdog_boot_cause"] = boot.get("cause") == "WATCHDOG"
        checks["landed_then_rearmed"] = bool(land and arm and boot) and arm in kh.after(after_reset, boot) and all(
            demo.check_demo_resume(arm).values())
        if arm:
            end = min(deadline, bites[1]["t_mono_ns"] - 1) if len(bites) > 1 else deadline
            recovery = next((p for p in poses if arm["t_mono_ns"] <= p["t_mono_ns"] <= end
                             and p["mode"] == "GUEST" and p["dist_m"] <= demo.HOVER_DIST_M), {})
        checks["back_at_target"] = bool(recovery)
    else:
        f = kh.follow(window, fid, "overrun" if kind == "creep-overrun" else kind)
        det, kill, start, rec = (f[k] for k in ("detect", "kill", "start", "recovered"))
        checks["fault_received"] = f["rx"].get("fault") == FAULT_CODES[kind]
        if not checks["fault_received"] or det.get("tier") != TIERS[kind] or det.get("pid") != old_pid:
            det = {}
        checks["kicker_detection"] = bool(det)
        if kind != "crash":
            checks["kill_old_controller"] = kill.get("ok") is True and kill.get("pid") == old_pid
        # The kicker performs the kill before emitting HANG/OVERRUN. Both precede the replacement.
        anchors = [e for e in (det, kill if kind != "crash" else {}) if e]
        checks["new_start"] = bool(start and old_pid and start.get("pid") and start["pid"] != old_pid
                                   and all(start in kh.after(window, e) for e in anchors))
        if det and checks["new_start"] and rec in kh.after(window, start) and rec.get("pid") == start.get("pid"):
            recovery = rec
        checks["recovered"] = bool(recovery)
        checks["no_bite"] = not bites
        safe = kh.first(kh.evs(window, "esc", "MODE", to="SAFE"))
        if safe:
            checks["safe_reason"] = safe.get("reason") in ("esc_cmd_stale", "guest_safe_state_req")
        elif kind == "crash" and recovery and recovery["t_mono_ns"] - command_ns <= 300 * MS:
            reaction_status = "no SAFE needed"
        else:
            checks["esc_safe"] = False

    if safe and det:
        reaction_status = "observed"
    checks["qmp_observed"] = not kh.evs(window, "qmp", "DISCONNECTED")
    return {
        "checks": checks, "outcome": "pass" if all(checks.values()) else "fail",
        "endpoints_ms_host": {"detection": kh.ms(command_ns, det.get("t_mono_ns")),
                              "reaction": kh.host_ms(det, safe), "recovery": kh.host_ms(det, recovery)},
        "reaction_status": reaction_status, "esc_safe_reason": safe.get("reason"),
        "t_recovery_host_ns": recovery.get("t_mono_ns"),
        "recovery_pose": recovery if kind == "stall" and recovery else None,
        "escalated_to_a_bite": kind not in STALLS and bool(bites),
    }


class TraceFlags:
    """Reduce complete simulator trace batches with the KH rules, including gaps spanning batches."""

    def __init__(self) -> None:
        self.last_step: list[int] = []
        self.last_reset = -1
        self.tail: dict[str, list[int]] = {k: [] for k in ("t_host_start_ns", "fresh", "guest_mono_ns")}

    def feed(self, cols: dict[str, list[int]], resets: tuple[int, ...] = ()) -> list[Record]:
        times = self.last_step + cols["t_host_start_ns"]
        flags = [{"event": "STEP_STALL", **s} for s in kh.host_step_stalls({"t_host_start_ns": times})]
        self.last_step = times[-1:]
        for k in self.tail:
            self.tail[k].extend(cols[k])
        if any(cols["fresh"]):
            for g in kh.command_gaps(self.tail, [], []):
                g.pop("label")  # the runner has the fault and reboot windows
                lo, hi = g["t_host_ns_of_the_last_command_before"], g["t_host_ns_of_the_next_command"]
                guest_gap = g["guest_gap_ms_guest_clock"]
                if (guest_gap is not None and guest_gap < 0) or any(lo <= reset <= hi for reset in (self.last_reset, *resets)):
                    g["guest_gap_ms_guest_clock"] = None
                flags.append({"event": "COMMAND_GAP", **g})
            fresh = self.tail["fresh"]
            last = len(fresh) - 1 - fresh[::-1].index(1)
            self.tail = {k: v[last:] for k, v in self.tail.items()}
        if resets:
            self.last_reset = resets[-1]
        return flags


def simulate(shm: str, qmp: str, log: Path, parent_pid: int) -> None:
    """The normal DEMO plant, event-ring reader, clock sync and sole QMP client in a separate process.

    The demo writes its in-memory trace at shutdown. Drain the same rows every 100 steps
    so a multi-hour run has bounded memory and the flags survive an interruption.
    """
    sys.path.insert(0, str(kh.fcq.SIM_SCRIPT.parent))
    import sim_bridge as sim

    with ExitStack() as stack:
        file, mm = sim.open_shm_file(shm)
        stack.callback(file.close)
        stack.callback(mm.close)
        client = sim.qmp_watch.QmpClient(sim.qmp_watch.connect("unix:" + qmp, timeout=5))
        stack.callback(client.close)
        client.handshake(timeout=5)
        stream = stack.enter_context(log.open("x", encoding="utf-8"))
        batch = io.StringIO()
        bridge = sim.abi.Bridge(mm)
        stack.callback(bridge.release)  # its views must go before mm.close (callbacks run last-in first)
        plant = sim.plant_mod.QuadPlant()
        period = 2 * round(plant.dt * SEC)
        sb = sim.SimBridge(plant, bridge, qmp=client, publish_every=2, esc_cmd_period_ns=period,
                           esc_arm_gap_ns=3 * period, log_file=batch, traj_file=batch, record_traj_ms=20,
                           step_trace_path=log.with_suffix(".bin"))
        stack.callback(sb.close)
        flags = TraceFlags()
        columns = sim.STEP_TRACE_COLUMNS
        def drain() -> None:
            trace = sb._trace
            if trace:
                cols = {k: trace[columns.index(k)::len(columns)].tolist() for k in flags.tail}
                resets = tuple(e["t_mono_ns"] for e in kh.evs(sb.events, "qmp", "RESET"))
                for flag in flags.feed(cols, resets):
                    print(json.dumps(flag, separators=(",", ":")), file=stream)
                del trace[:]
            # Publish the flags before the trajectory samples that can close this observation.
            stream.write(batch.getvalue())
            stream.flush()
            batch.seek(0)
            batch.truncate()
            sb.events.clear()
            sb.cmd_ages.clear()

        def tick(_bridge: Any) -> None:
            if sb.steps % 100 == 0:
                drain()
                if os.getppid() != parent_pid:
                    raise KeyboardInterrupt

        try:
            sb.run(1e9, pace="realtime", guest=tick)
        except KeyboardInterrupt:
            pass
        finally:
            drain()
            sb._step_trace_path = None  # every complete row has already been reduced


class EventLog(kh.fcq.Sim):
    """Incremental JSONL reader and mark() interface used by Kh.start_fc."""

    def __init__(self, path: Path) -> None:
        self.log_path = path
        self._pos, self._partial, self._records = 0, b"", []

    def take(self) -> list[Record]:
        batch = self.records()
        self._records = []
        return batch


def diagnostics(records: list[Record], command_ns: int, end_ns: int) -> Record:
    stalls = kh.fcq.find_stalls(records, [])
    stalls.extend({k: v for k, v in e.items() if k != "event"} for e in records if e.get("event") == "STEP_STALL")
    after_command = [e for e in records if e.get("t_mono_ns", -1) >= command_ns]
    bite = kh.first(kh.evs(after_command, "qmp", "WATCHDOG"))
    after_bite = kh.after(after_command, bite) if bite else []
    arm = kh.first(kh.evs(after_bite, "esc", "MODE", to="GUEST"))
    start = kh.first(kh.evs(after_command, "flightctl", "START"))
    rec = kh.first(kh.evs(after_command, "kicker", "RECOVERED"))
    fault_end = (start or rec).get("t_mono_ns", end_ns)
    gaps = []
    for e in records:
        if e.get("event") != "COMMAND_GAP":
            continue
        gap = {k: v for k, v in e.items() if k != "event"}
        lo, hi = gap["t_host_ns_of_the_last_command_before"], gap["t_host_ns_of_the_next_command"]
        if bite and lo < arm.get("t_mono_ns", end_ns) and hi > bite["t_mono_ns"]:
            gap.update(label="bite_reboot", guest_gap_ms_guest_clock=None)
        elif lo < fault_end and hi > command_ns:
            gap["label"] = "fault_gap"
        else:
            gap["label"] = "guest_pause"
        gaps.append(gap)
    return {"vm_stalls_over_100_ms": stalls, "command_gaps_of_5_or_more_host_steps": gaps}


def failure_bound(n: int, failures: int) -> Record:
    if not 0 <= failures <= n:
        raise ValueError("invalid failure count")
    if not failures:
        return {"n": n, "failures": 0, "method": "rule of three", "upper_95": 3 / n if n else None}
    # One-sided Clopper-Pearson. Solve P(Binomial(n, p) <= failures) = 0.05.
    # Log-space evaluation stays finite for larger campaigns and extreme proportions.
    log_choose = [math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                  for i in range(failures + 1)]
    lo, hi = failures / n, 1.0
    for _ in range(60):
        p = (lo + hi) / 2
        if p == lo or p == hi:
            break
        terms = [c + i * math.log(p) + (n - i) * math.log1p(-p) for i, c in enumerate(log_choose)]
        top = max(terms)
        if top + math.log(sum(math.exp(x - top) for x in terms)) > math.log(0.05):
            lo = p
        else:
            hi = p
    return {"n": n, "failures": failures, "method": "one-sided Clopper-Pearson", "upper_95": hi}


def aggregate(rows: list[Record]) -> Record:
    counts = Counter(r["outcome"] for r in rows)
    endpoints = {}
    for name in ENDPOINTS:
        stats = kh.spread([r["endpoints_ms_host"][name] for r in rows])
        endpoints[name] = {k: stats[k] for k in ("n", "p50", "p99", "max")}
    return {"n": len(rows), "outcomes": {"pass": counts["pass"], "fail": counts["fail"]},
            "endpoints_ms_host": endpoints, "reaction_status": dict(Counter(r["reaction_status"] for r in rows))}


def summarize(rows: list[Record], n: int, seed: int, versions: Record, aborted: str | None) -> Record:
    by_class = {}
    for kind in TIERS:
        if kind not in OLD_KINDS and not any(r["class"] == kind for r in rows):
            continue
        group = aggregate([r for r in rows if r["class"] == kind])
        group["failure_rate"] = failure_bound(group["n"], group["outcomes"]["fail"])
        by_class[kind] = group
    escalations = [r["fault_id"] for r in rows if r["escalated_to_a_bite"]]
    def flags(key: str) -> list[Record]:
        return [{"fault_id": r["fault_id"], "session": r["session"], **flag} for r in rows for flag in r[key]]
    gaps = flags("command_gaps_of_5_or_more_host_steps")
    complete = len(rows) == n
    sessions = {r["session"]: r["versions"] for r in rows}
    reported_versions = {}
    for key in VERSION_KEYS:
        values = sorted({v[key] for v in [versions, *sessions.values()] if key in v})
        reported_versions[key] = values[0] if len(values) == 1 else values
    return {
        "label": LABEL, **reported_versions, "versions_by_session": sessions, "seed": seed, "planned": n, "n": len(rows),
        "complete": complete, "aborted": aborted, "pass": complete and aborted is None and all(r["outcome"] == "pass" for r in rows),
        "pass_rules": "docs/decisions.md CAMP-01", "raw": f"results/raw/campaign-{seed}.jsonl",
        "timing_note": "Endpoints in ms on the host monotonic clock, guest events at simulator read time. Nearest-rank percentiles.",
        "outcomes": aggregate(rows)["outcomes"], "per_class": by_class,
        "per_tier": {str(t): aggregate([r for r in rows if r["tier"] == t]) for t in (1, 2, 3)},
        "tier_1_2_escalations_to_a_bite": {"count": len(escalations), "fault_ids": escalations, "target": 0},
        "interrupted_fault_ids": [r["fault_id"] for r in rows if r["checks"].get("uninterrupted_observation") is False],
        "vm_stalls_over_100_ms": flags("vm_stalls_over_100_ms"),
        "command_gaps_of_5_or_more_host_steps": gaps, "guest_pauses": [g for g in gaps if g["label"] == "guest_pause"],
    }


def sync_dir(directory: Path) -> None:
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_json(path: Path, data: Record) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, allow_nan=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)


class Journal:
    """One fsynced result per slot. A write-ahead intent prevents replay after uncertain delivery."""

    def __init__(self, directory: Path, seed: int, kinds: list[str], resume: bool) -> None:
        self.seed, self.kinds = seed, kinds
        self.path = directory / f"campaign-{seed}.jsonl"
        self.pending = self.path.with_suffix(".pending")
        self.rows: list[Record] = []
        if not resume:
            if self.pending.exists() or self.path.exists():
                raise ValueError("journal exists, use the same seed and count with --resume")
            self.path.touch(exist_ok=False)
            sync_dir(directory)
            return
        if not self.path.exists():
            raise ValueError("no journal for this seed")
        intent = json.loads(self.pending.read_bytes()) if self.pending.exists() else None
        with self.path.open("rb+") as f:
            while True:
                offset = f.tell()
                line = f.readline()
                if not line:
                    break
                fid = len(self.rows) + 1
                if not line.endswith(b"\n"):
                    # Only our outstanding append may have torn. Never skip a damaged committed line.
                    self.check_slot(intent, fid)
                    f.truncate(offset)
                    f.flush()
                    os.fsync(f.fileno())
                    break
                row = json.loads(line)
                self.check_slot(row, fid)
                self.check_result(row)
                self.rows.append(row)
        if intent is not None:
            fid = intent["fault_id"]
            self.check_slot(intent, fid)
            if fid == len(self.rows) + 1:
                self.finish(replay_pending(directory, intent))
            elif fid == len(self.rows) and all(self.rows[-1].get(k) == v for k, v in intent.items()):
                self.pending.unlink()
            else:
                raise ValueError("pending fault disagrees with journal")

    def check_slot(self, row: Record | None, fid: int) -> None:
        if not isinstance(row, dict) or type(fid) is not int or not 1 <= fid <= len(self.kinds):
            raise ValueError("invalid or torn journal record")
        kind = self.kinds[fid - 1]
        expected = (self.seed, len(self.kinds), fid, kind, TIERS[kind])
        if tuple(row.get(k) for k in ("seed", "planned", "fault_id", "class", "tier")) != expected:
            raise ValueError(f"journal disagrees with schedule at fault {fid}")
        session = row.get("session")
        if (not isinstance(session, str) or not session or session in (".", "..") or Path(session).name != session
                or not all(row.get("versions", {}).get(k) for k in VERSION_KEYS)):
            raise ValueError(f"missing run metadata at fault {fid}")

    @staticmethod
    def check_result(row: Record) -> None:
        endpoints = row.get("endpoints_ms_host", {})
        checks = row.get("checks")
        if (not isinstance(checks, dict) or not checks or not all(type(v) is bool for v in checks.values())
                or row.get("outcome") != ("pass" if all(checks.values()) else "fail")
                or not isinstance(endpoints, dict) or set(endpoints) != set(ENDPOINTS)
                or any(v is not None and (type(v) not in (int, float) or not math.isfinite(v))
                       for v in endpoints.values())
                or not isinstance(row.get("escalated_to_a_bite"), bool)
                or row.get("reaction_status") not in ("observed", "missing", "no SAFE needed")
                or not all(isinstance(row.get(k), list) for k in ("vm_stalls_over_100_ms", "command_gaps_of_5_or_more_host_steps"))):
            raise ValueError("invalid journal outcome or measurements")

    def begin(self, session: str, versions: Record, old_pid: int | None = None, log_offset: int = 0) -> Record:
        i = len(self.rows)
        kind = self.kinds[i]
        intent = {"seed": self.seed, "planned": len(self.kinds), "fault_id": i + 1, "class": kind,
                  "tier": TIERS[kind], "session": session, "versions": versions, "old_pid": old_pid,
                  "log_offset": log_offset}
        self.check_slot(intent, i + 1)
        atomic_json(self.pending, intent)
        return intent

    def finish(self, row: Record) -> None:
        self.check_slot(row, len(self.rows) + 1)
        self.check_result(row)
        with self.path.open("ab") as f:
            f.write(json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n")
            f.flush()
            os.fsync(f.fileno())
        self.rows.append(row)
        self.pending.unlink()
        sync_dir(self.path.parent)


def interrupted() -> Record:
    return {"outcome": "fail", "checks": {"uninterrupted_observation": False},
            "reason": "interrupted with delivery or outcome unconfirmed", "t_command_host_ns": None,
            "endpoints_ms_host": dict.fromkeys(ENDPOINTS), "escalated_to_a_bite": False,
            "reaction_status": "missing", "vm_stalls_over_100_ms": [], "command_gaps_of_5_or_more_host_steps": []}


def evidence(events: list[Record]) -> list[Record]:
    return [e for e in events if e.get("src") in ("kicker", "flightctl", "seu-inject", "esc", "qmp")
            and e.get("event") != "FEATURES"]


def replay_pending(directory: Path, intent: Record) -> Record:
    row = {**intent, **interrupted()}
    t = intent.get("t_command_host_ns")
    path = directory / intent["session"] / "events.jsonl"
    if t is not None and path.is_file():
        events, poses = [], []
        with path.open("rb") as f:
            f.seek(intent["log_offset"])
            for line in f:
                if not line.endswith(b"\n"):
                    break
                record = json.loads(line)
                if record.get("t_mono_ns", 0) > t + RETURN_LIMIT:
                    break
                if "qpos" in record:
                    poses.append(pose_sample(record))
                else:
                    events.append(record)
        observed = classify(intent["class"], intent["fault_id"], t, intent["old_pid"], events, poses,
                            intent.get("ramp_ms", 0))
        observed["checks"]["uninterrupted_observation"] = False
        row.update(observed, **diagnostics(events, t, t + RETURN_LIMIT), events=evidence(events), outcome="fail")
    row["t_command_host_ns"] = t
    return row


VERSION_KEYS = ("qemu_version", "sdp_version", "mujoco_version")


class GuestUnavailable(Exception):
    pass


class DeadlineConsole(kh.TimedConsole):
    """Cap the KH shell and driver waits by the single CAMP return deadline."""
    deadline: int

    def wait_for(self, pattern: str, start: int, timeout: float) -> Any:
        remaining = (self.deadline - time.monotonic_ns()) / SEC
        if remaining <= 0:
            raise GuestUnavailable
        return super().wait_for(pattern, start, min(timeout, remaining))


class Hover:
    def __init__(self) -> None:
        self.since: int | None = None
        self.last = 0

    def update(self, p: Record) -> None:
        t = p["t_mono_ns"]
        if t - self.last > demo.TRAJ_MAX_GAP_NS:
            self.since = None
        if p["mode"] == "GUEST" and p["dist_m"] <= demo.HOVER_DIST_M and p["tilt_deg"] < demo.HOVER_TILT_DEG:
            if self.since is None:
                self.since = t
        else:
            self.since = None
        self.last = t

    def ready(self, now: int, after: int) -> bool:
        return (self.since is not None and 0 <= now - self.last <= demo.TRAJ_MAX_GAP_NS
                and self.last - max(after, self.since) >= SPACING)


class Campaign:
    def __init__(self, guest: kh.Kh, log: EventLog, worker: subprocess.Popen, session: str, fc_args: str = ""):
        self.guest, self.log, self.worker, self.session = guest, log, worker, session
        self.fc_args = fc_args  # extra flightctl options; HAM restarts flightctl with the same ones
        self.console = guest.console
        self.mark = self.console.size()
        self.pid: int | None = None
        self.records: list[Record] = []
        self.poses: list[Record] = []
        self.hover = Hover()
        self.boot = 0
        self.fresh = 0
        self.boot_pending = False
        self.origin = time.monotonic_ns()

    def start_window(self, origin: int) -> None:
        self.origin = origin
        self.console.deadline = origin + RETURN_LIMIT

    def startup(self) -> None:
        self.boot += 1
        self.guest.shell_ready()
        self.guest.bring_up(str(self.boot))
        self.guest.start_fc(str(self.boot), *([self.fc_args] if self.fc_args else []))
        self.guest.instances.clear()  # discard shell transcripts

    def poll(self) -> None:
        if self.worker.poll() is not None:
            raise RuntimeError("simulator stopped")
        for e in self.log.take():
            if "qpos" in e:
                p = pose_sample(e)
                self.poses.append(p)
                self.hover.update(p)
            else:
                self.records.append(e)
                if e.get("src") == "flightctl" and e["event"] == "START":
                    self.pid = e["pid"]
                    self.hover = Hover()
                if e.get("src") == "kicker" and e["event"] in ("CTL_DIED", "HANG", "OVERRUN", "RECOVERED"):
                    self.hover = Hover()
                if e.get("src") == "esc" and e["event"] == "MODE":
                    self.hover = Hover()
                if e.get("src") == "qmp" and e["event"] == "RESET":
                    self.pid = None
                    self.hover = Hover()
                    self.boot_pending = True
                    self.console.deadline = self.origin + RETURN_LIMIT
                if e.get("src") == "sim-bridge" and e["event"] == "STATS":
                    # An answering controller is a live guest even if the plant is still off target.
                    if not self.boot_pending and e["fresh_cmds"] > self.fresh:
                        if e["t_mono_ns"] > self.console.deadline:
                            raise GuestUnavailable
                        self.console.deadline = max(self.console.deadline, e["t_mono_ns"] + RETURN_LIMIT)
                    self.fresh = e["fresh_cmds"]
                if e.get("src") == "qmp" and e["event"] == "DISCONNECTED":
                    raise RuntimeError("simulator lost QMP")
        # The console boot marker also works when a QMP RESET record is missing.
        # Keep enough overlap for a boot marker split across serial reads.
        end = self.console.size()
        marker = b"Startup complete"
        with self.console.lock:
            offset = self.console.buf.find(marker, self.mark, end)
        self.mark = max(self.mark, end - len(marker) + 1)
        if offset >= 0:
            self.mark = offset + len(marker)
            boot_ns = self.console.time_of(offset + len(marker) - 1)
            if boot_ns > self.console.deadline:
                raise GuestUnavailable
            self.console.deadline = boot_ns + RETURN_LIMIT
            self.boot_pending = False
            self.hover = Hover()
            self.pid = None
            self.startup()

    def wait_initial(self) -> None:
        self.mark = 0
        self.start_window(time.monotonic_ns())
        self.wait_ready()

    def wait_ready(self) -> None:
        while True:
            self.poll()
            now = time.monotonic_ns()
            if now >= self.console.deadline:
                raise GuestUnavailable
            if self.pid and self.hover.ready(now, self.origin):
                return
            time.sleep(0.05)

    def run_fault(self, journal: Journal, versions: Record) -> None:
        # Initial and between-fault diagnostics belong to the next completed observation.
        self.wait_ready()
        pre = self.records
        self.records, self.poses = [], []
        old_pid = self.pid
        intent = journal.begin(self.session, versions, old_pid, self.log._pos - len(self.log._partial))
        fid, kind = intent["fault_id"], intent["class"]
        ramp = ramp_ms(kind, intent["seed"], fid)
        if ramp:
            intent["ramp_ms"] = ramp
        command = fault_command(kind, fid, ramp)
        self.hover = Hover()
        error = None
        command_ns = time.monotonic_ns()
        try:
            self.console.send(command + "\n")  # exactly one send, including a failed injection
            intent["t_command_host_ns"] = command_ns
            atomic_json(journal.pending, intent)
            self.start_window(command_ns)
            deadline = command_ns + timeout_ns(kind) + ramp * MS
            while True:
                self.poll()
                now = time.monotonic_ns()
                result = classify(kind, fid, command_ns, old_pid, self.records, self.poses, ramp)
                settled = result["outcome"] == "pass" or now >= deadline
                after = result["t_recovery_host_ns"] or command_ns
                if now >= self.console.deadline:
                    raise GuestUnavailable
                if settled and self.pid and self.hover.ready(now, after):
                    break
                time.sleep(0.05)
        except (GuestUnavailable, KeyboardInterrupt, OSError, RuntimeError) as exc:
            error = exc
            result = classify(kind, fid, command_ns, old_pid, self.records, self.poses, ramp)
            if not isinstance(exc, GuestUnavailable):
                result["checks"]["uninterrupted_observation"] = False
                result["outcome"] = "fail"
        end = time.monotonic_ns()
        stopped = None
        if error is not None:
            stopped = GUEST_TIMEOUT if isinstance(error, GuestUnavailable) else "interrupted observation"
        journal.finish({**intent, **result, "command": command, "t_command_host_ns": command_ns, "stopped": stopped,
                        "t_end_host_ns": end, "events": evidence(self.records), **diagnostics(pre + self.records, command_ns, end)})
        self.records = kh.evs(self.records, "sim-bridge", "STATS")[-1:]  # carry the boundary STATS interval
        print(f"{fid}/{len(journal.kinds)} {kind} {result['outcome']}", flush=True)
        if error is not None:
            raise error


def stop_process(proc: subprocess.Popen, console: DeadlineConsole | None = None) -> None:
    if proc.poll() is None:
        try:
            if console is None:
                proc.send_signal(signal.SIGINT)
            else:
                console.send("\x01x")
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()


def simulator_python() -> str:
    python = REPO / ".venv" / "bin" / "python"
    return str(python) if python.is_file() else sys.executable


def exec_vm(parent_pid: int) -> None:
    """Tie the private QEMU to the runner even if the runner is killed between checkpoints (Linux)."""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG, survives exec
        raise OSError("could not bind QEMU lifetime to runner")
    if os.getppid() == parent_pid:
        script = str(REPO / "scripts" / "run-qemu.sh")
        os.execl(script, script)


@contextmanager
def live_session(raw: Path, first_id: int, fc_args: str = ""):
    """One clean image per invocation. The simulator and QMP connection span guest resets."""
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="tether-campaign-")))
        shm_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm", prefix="tether-campaign-")))
        shm, qmp = str(shm_dir / "bridge"), str(work / "qmp.sock")
        with open(shm, "xb") as f:
            f.truncate(4 * 1024 * 1024)
        fresh = work / "image"
        kh.fcq.fresh_image(Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image")), fresh)
        env = dict(os.environ, TETHER_IMAGE_DIR=str(fresh), TETHER_QMP=qmp, TETHER_SHM=shm,
                   TETHER_SHM_SIZE="4M", TETHER_SMP="2")
        runner = str(Path(__file__).resolve())
        parent = str(os.getpid())
        proc = subprocess.Popen([sys.executable, runner, "_vm", parent], cwd=REPO, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, start_new_session=True)
        console = DeadlineConsole(proc)
        stack.callback(stop_process, proc, console)
        console.deadline = time.monotonic_ns() + RETURN_LIMIT
        if console.wait_for("Startup complete", 0, 300) is None:
            raise GuestUnavailable
        directory = Path(tempfile.mkdtemp(prefix=f"session-{first_id}-", dir=raw))
        session = str(directory.name)
        log = EventLog(directory / "events.jsonl")
        worker = subprocess.Popen([simulator_python(), runner, "_sim", shm, qmp, str(log.log_path), parent],
                                  start_new_session=True, cwd=REPO)
        stack.callback(stop_process, worker)
        guest = kh.Kh(console, 300, shm, directory, qmp)
        guest.sim = log
        run = Campaign(guest, log, worker, session, fc_args)
        while not log.records():
            if worker.poll() is not None or time.monotonic_ns() >= console.deadline:
                raise RuntimeError("simulator startup failed")
            time.sleep(0.05)
        run.wait_initial()
        yield run


def installed_versions(sdp: str) -> Record:
    qemu = subprocess.run([os.environ.get("QEMU", "qemu-system-x86_64"), "--version"], capture_output=True,
                          check=True, text=True).stdout.splitlines()[0]
    mujoco = subprocess.run([simulator_python(), "-c", "import mujoco; print(mujoco.__version__)"],
                            capture_output=True, check=True, text=True).stdout.strip()
    return {"qemu_version": qemu, "sdp_version": sdp, "mujoco_version": mujoco}


@contextmanager
def campaign_lock(raw: Path):
    import fcntl  # WSL2 advisory lock, released by the OS even on process death
    with (raw / ".campaign.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another campaign is using this results directory") from None
        yield


def execute(args: argparse.Namespace, results: Path) -> int:
    mix = parse_mix(args.mix) if getattr(args, "mix", None) else None
    kinds = schedule(args.n, args.seed, mix)
    raw = results / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    summary = results / (f"campaign-mix-{args.n}-{args.seed}.json" if mix else f"campaign-{args.n}.json")
    with campaign_lock(raw):
        if summary.exists() and (not args.resume or json.loads(summary.read_bytes()).get("seed") != args.seed):
            raise ValueError(f"{summary.name} already belongs to a recorded run")
        journal = Journal(raw, args.seed, kinds, args.resume)
        versions = journal.rows[-1]["versions"] if journal.rows else {}
        aborted = None
        if len(journal.rows) < args.n:
            versions = installed_versions(args.sdp_version)
            try:
                fc_args = "-F" if getattr(args, "features", False) else ""
                with live_session(raw, len(journal.rows) + 1, fc_args) as run:
                    while len(journal.rows) < args.n:
                        run.run_fault(journal, versions)
            except GuestUnavailable:
                aborted = GUEST_TIMEOUT
            except KeyboardInterrupt:
                aborted = "interrupted"
            except (OSError, RuntimeError, ValueError) as exc:
                aborted = f"harness error ({type(exc).__name__})"
        else:
            aborted = journal.rows[-1].get("stopped")
        result = summarize(journal.rows, args.n, args.seed, versions, aborted)
        if getattr(args, "features", False):
            result["flightctl_extra_args"] = "-F"
        if mix:
            result["mix"], result["ramp_ms_range"] = mix, list(RAMP_MS)
        atomic_json(summary, result)
        print(f"{summary.name}  {len(journal.rows)}/{args.n}  {result['outcomes']}", flush=True)
        if aborted:
            print(aborted)
        return 0 if result["pass"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-n", type=int, help="total faults: a positive multiple of four (default 1000), or the sum of --mix")
    ap.add_argument("--mix", help="class=count,... (SOFIE-04), for example creep-overrun=100,crash=50")
    ap.add_argument("--seed", type=int, default=1, help="shuffle seed (default 1)")
    ap.add_argument("--resume", action="store_true", help="continue the journal for this seed and count")
    ap.add_argument("--sdp-version", default="8.0.6", help="SDP version used to build the image")
    ap.add_argument("--features", action="store_true", help="start flightctl with -F (10 ms FEATURES events)")
    args = ap.parse_args(argv)
    try:
        if args.n is None:
            args.n = sum(parse_mix(args.mix).values()) if args.mix else 1000
        return execute(args, REPO / "results")
    except ValueError as exc:
        ap.exit(2, f"campaign: {exc}\n")
    except (OSError, ImportError, subprocess.SubprocessError) as exc:
        ap.exit(2, f"campaign setup failed ({type(exc).__name__}). Check the WSL2 image and Python environment.\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_sim"]:
        try:
            simulate(sys.argv[2], sys.argv[3], Path(sys.argv[4]), int(sys.argv[5]))
        except Exception as exc:
            sys.exit(f"campaign simulator failed ({type(exc).__name__})")
    elif sys.argv[1:2] == ["_vm"]:
        exec_vm(int(sys.argv[2]))
    else:
        def interrupt(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt

        if sys.platform == "linux":
            signal.signal(signal.SIGTERM, interrupt)
            signal.signal(signal.SIGHUP, interrupt)
        sys.exit(main())
