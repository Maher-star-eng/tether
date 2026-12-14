#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Automated 6-scenario QEMU verification & benchmark suite for TETHER BlackBox (devp-ivshmem -T).

Executes all 6 pre-registered scenarios of docs/decisions.md BLACKBOX-01 in QEMU/KVM (WSL2) and
writes results/blackbox-qemu.json (plus raw transcripts and .kev captures in results/raw/):

  1  STALL-01 dual-vCPU max-FIFO freeze (`seu-inject stall -d 3000`) -> < 5 ms host QMP autopsy
     + post-reboot guest `tetherctl autopsy` / `dump-kev` + QNX SDP `traceprinter -f` exit 0
  2  KD-01 supervisor kill (`slay -s KILL kicker`) -> ~1,010 ms 500 Hz flight preserved in 1.0 MiB
     bank without ring-wrap loss -> `SUPERVISOR_KILLED` + `traceprinter -f` exit 0
  3  Restart storm (`too_many_recoveries`) -> 4 rapid `flightctl` crashes escalating to watchdog
     bite -> `RESTART_STORM` with respawn PIDs preserved via `PROCMGR_EVENT_PROCESS_CREATE`
  4  Negative control (same-boot `slay -s KILL devp-ivshmem`) -> `/dev/shmem/tether_ktrace_nonce`
     matches BAR2 `boot_nonce` -> 0 false autopsies, prior frozen vault preserved intact
  5  PAUSE-01 empirical closure -> `< 60 us` in-place Ring-0 scan distinguishing normal guest
     scheduling (`GUEST_PREEMPTION`) from host-scheduler vCPU steal (`HYPERVISOR_VCPU_STEAL`,
     0 guest Ring-0 events across multi-ms RDTSC jump; zero SIGSTOP, zero QMP stop)
  6  500 Hz control-loop overhead A/B (`-T` off vs `-T` on) -> 0 user-space logger threads,
     both satisfying GATE-01 500 Hz limits (>= 495 Hz, <= 1% missed, echo p99 < 10 ms)

All guest/VM timings are labelled "QEMU/KVM nested in WSL2" and obey the single-clock rule (CLOCK-01).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import mmap
import multiprocessing
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

REPO = Path(__file__).resolve().parents[2]
for sub in (
    ("apps", "kicker", "test"),
    ("tools", "wdtctl"),
    ("host", "bridge"),
):
    p = str(REPO.joinpath(*sub))
    if p not in sys.path:
        sys.path.insert(0, p)

import abi  # noqa: E402
import ktrace as host_ktrace  # noqa: E402
import run_kh_qemu as kh  # noqa: E402
from run_wdt_qemu import key_lines, last_event, sha256  # noqa: E402

fcq = kh.fcq
Record = dict[str, Any]

PUBLISHER = REPO / "tools" / "killtest" / "shm_pingpong.py"
DEFAULT_JSON = REPO / "results" / "blackbox-qemu.json"
DEFAULT_RAW_DIR = REPO / "results" / "raw"

SCENARIO_ORDER = ("1", "2", "3", "4", "5", "6")
SCENARIO_TITLES = {
    "1": "STALL-01 dual-vCPU freeze: <5ms host QMP autopsy + post-reboot guest autopsy + traceprinter",
    "2": "KD-01 supervisor kill: 1.0 MiB bank preserves SIGKILL across ~1s 500 Hz flight",
    "3": "Restart storm (too_many_recoveries): live PID roster preserves respawned flightctl PIDs",
    "4": "Negative control: mid-boot slay devp-ivshmem -> 0 false autopsies, frozen vault intact",
    "5": "PAUSE-01 empirical closure: <60us Ring-0 scan (HYPERVISOR_VCPU_STEAL vs GUEST_PREEMPTION)",
    "6": "500 Hz control-loop overhead A/B (-T off vs -T on): 0 reader threads, GATE-01 compliance",
}


# -------------------------------------------------------------------------------------------------
# Pure check helpers (unit-tested without QEMU or QNX SDP)
# -------------------------------------------------------------------------------------------------
def parse_jsonl_event(text: str, src: str, event_name: str) -> Record:
    """Parse the last JSONL object matching (src, event_name), supporting nested dicts."""
    found: Record = {}
    for raw_line in text.splitlines():
        s = raw_line.strip()
        idx = s.find("{")
        if idx < 0:
            continue
        s = s[idx:]
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("src") == src and obj.get("event") == event_name:
            found = obj
    return found


def check_traceprinter_result(
    returncode: int,
    stdout_text: str,
    stderr_text: str,
    required_names: tuple[str, ...] = (),
) -> tuple[dict[str, bool], Record]:
    combined = stdout_text + "\n" + stderr_text
    err_lines = [
        ln.strip()
        for ln in combined.splitlines()
        if re.search(r"TRACEPRINTER:.*error|corrupt|invalid header", ln, re.I)
    ]
    name_counts = {nm: stdout_text.count(nm) for nm in required_names}
    checks = {
        "traceprinter_exit_0": returncode == 0,
        "traceprinter_zero_parse_or_corrupt_errors": len(err_lines) == 0 and len(stderr_text.strip()) == 0,
        "traceprinter_decoded_events_present": len(stdout_text.splitlines()) > 100,
    }
    for nm in required_names:
        checks[f"traceprinter_resolves_{nm}"] = name_counts[nm] > 0
    return checks, {
        "exit_code": returncode,
        "decoded_lines": len(stdout_text.splitlines()),
        "stderr_bytes": len(stderr_text),
        "error_lines": err_lines[:10],
        "resolved_name_counts": name_counts,
    }


def check_scenario_1_stall(
    host_bb: Record,
    guest_aut: Record,
    guest_evring_bb: Record,
    dump_kev_rec: Record,
    tp_checks: dict[str, bool],
    evring_bad_json: int,
) -> dict[str, bool]:
    wd = guest_aut.get("watchdog") or {}
    return {
        "host_qmp_autopsy_present": bool(host_bb),
        "host_qmp_decode_under_5ms": (
            host_bb.get("decode_ms_host") is not None and float(host_bb["decode_ms_host"]) < 5.0
        ),
        "host_verdict_VCPU_STARVATION": host_bb.get("verdict") == "VCPU_STARVATION",
        "host_culprit_seu_inject_prio_ge_250": (
            host_bb.get("culprit") == "seu-inject" and int(host_bb.get("culprit_prio") or 0) >= 250
        ),
        "host_victim_kicker_starved_ge_500ms": (
            host_bb.get("victim") == "kicker" and float(host_bb.get("starved_ms") or 0.0) >= 500.0
        ),
        "guest_evring_autopsy_received_clean_json": (
            bool(guest_evring_bb)
            and guest_evring_bb.get("verdict") == "VCPU_STARVATION"
            and evring_bad_json == 0
        ),
        "guest_tetherctl_autopsy_corroborates": (
            wd.get("verdict") == "VCPU_STARVATION"
            and wd.get("culprit_name") == "seu-inject"
            and int(wd.get("culprit_prio") or 0) >= 250
            and int(wd.get("total_events") or 0) >= 10000
        ),
        "guest_dump_kev_matches_host_kev_bytes": (
            int(dump_kev_rec.get("bytes") or -1) == int(host_bb.get("kev_bytes") or -2)
            and int(dump_kev_rec.get("bytes") or 0) > 100_000
        ),
        **tp_checks,
    }


def check_scenario_2_kd01(
    host_bb: Record,
    guest_aut: Record,
    tp_checks: dict[str, bool],
) -> dict[str, bool]:
    wd = guest_aut.get("watchdog") or {}
    h_k2b = float(host_bb.get("kill_to_bite_ms") or 0.0)
    g_k2b = float(wd.get("kill_to_bite_ns") or 0) / 1e6
    return {
        "host_qmp_decode_under_5ms": (
            host_bb.get("decode_ms_host") is not None and float(host_bb["decode_ms_host"]) < 5.0
        ),
        "host_verdict_SUPERVISOR_KILLED": host_bb.get("verdict") == "SUPERVISOR_KILLED",
        "guest_verdict_SUPERVISOR_KILLED": wd.get("verdict") == "SUPERVISOR_KILLED",
        "victim_is_kicker_sigkill_9": (
            host_bb.get("victim") == "kicker"
            and wd.get("victim_name") == "kicker"
            and int(wd.get("signal_num") or 0) == 9
        ),
        "1mib_bank_preserved_sigkill_across_1s_flight": (
            700.0 <= h_k2b <= 1500.0
            and 700.0 <= g_k2b <= 1500.0
            and int(wd.get("flightctl_frames_after_kill") or 0) >= 100
        ),
        **tp_checks,
    }


def check_scenario_3_restart_storm(
    host_bb: Record,
    guest_aut: Record,
    withheld_rec: Record,
    tp_checks: dict[str, bool],
) -> dict[str, bool]:
    wd = guest_aut.get("watchdog") or {}
    rpids = wd.get("respawn_pids") or []
    return {
        "kicker_withheld_too_many_recoveries": withheld_rec.get("reason") == "too_many_recoveries",
        "host_qmp_decode_under_5ms": (
            host_bb.get("decode_ms_host") is not None and float(host_bb["decode_ms_host"]) < 5.0
        ),
        "host_verdict_RESTART_STORM": host_bb.get("verdict") == "RESTART_STORM",
        "guest_verdict_RESTART_STORM": wd.get("verdict") == "RESTART_STORM",
        "respawn_count_ge_3_and_distinct_pids_tracked": (
            int(wd.get("respawn_count") or 0) >= 3 and len(set(rpids)) >= 4
        ),
        **tp_checks,
    }


def check_scenario_4_negative_control(
    hdr_before: Record | None,
    hdr_after: Record | None,
    false_watchdog_autopsies: list[Record],
    aut_after: Record,
    data_resumed: bool,
) -> dict[str, bool]:
    wd = aut_after.get("watchdog") or {}
    return {
        "ktrace_hdr_valid_before_and_after": hdr_before is not None and hdr_after is not None,
        "boot_nonce_matched_same_boot_restarts_incremented": (
            hdr_before is not None
            and hdr_after is not None
            and hdr_after.get("boot_nonce") == hdr_before.get("boot_nonce")
            and int(hdr_after.get("same_boot_restarts") or 0)
            == int(hdr_before.get("same_boot_restarts") or 0) + 1
        ),
        "active_and_frozen_banks_unchanged": (
            hdr_before is not None
            and hdr_after is not None
            and hdr_after.get("active_bank") == hdr_before.get("active_bank")
            and hdr_after.get("frozen_bank") == hdr_before.get("frozen_bank")
            and hdr_after.get("has_frozen_autopsy") == 1
        ),
        "zero_false_watchdog_autopsies_emitted": len(false_watchdog_autopsies) == 0,
        "frozen_prior_reset_vault_preserved_intact": (
            wd.get("verdict") == "VCPU_STARVATION" and wd.get("culprit_name") == "seu-inject"
        ),
        "flightctl_reconnected_without_restart": data_resumed,
    }


def check_scenario_5_pause01(
    guest_snap: Record,
    steal_ev: Record,
    steal_aut_pause: Record,
) -> dict[str, bool]:
    gp = guest_snap.get("pause") or {}
    scan_ns_guest = int(gp.get("scan_duration_ns") or 999_999_999)
    scan_ns_steal = int(steal_aut_pause.get("scan_duration_ns") or 999_999_999)
    return {
        "guest_activity_classified_GUEST_PREEMPTION": (
            gp.get("verdict") == "GUEST_PREEMPTION"
            and int(gp.get("events_in_gap") or 0) > 0
            and int(gp.get("irqs_in_window") or 0) > 0
        ),
        "guest_scan_under_60us": 0 < scan_ns_guest < 60_000,
        "hypervisor_steal_classified_HYPERVISOR_VCPU_STEAL": (
            steal_ev.get("verdict") == "HYPERVISOR_VCPU_STEAL"
            and int(steal_ev.get("events_in_gap", -1)) == 0
            and float(steal_ev.get("max_gap_ms") or 0.0) >= 3.0
        ),
        "steal_scan_under_60us": 0 < scan_ns_steal < 60_000,
    }


def check_scenario_6_overhead_ab(
    off_metrics: Record,
    on_metrics: Record,
) -> dict[str, bool]:
    return {
        "off_threads_eq_1_zero_reader_threads": int(off_metrics.get("driver_threads") or 0) == 1,
        "on_threads_eq_1_zero_reader_threads": int(on_metrics.get("driver_threads") or 0) == 1,
        "off_gate01_rate_ge_495hz": float(off_metrics.get("rate_hz") or 0.0) >= 495.0,
        "on_gate01_rate_ge_495hz": float(on_metrics.get("rate_hz") or 0.0) >= 495.0,
        "off_gate01_missed_le_1pct": float(off_metrics.get("missed_share") or 1.0) <= 0.01,
        "on_gate01_missed_le_1pct": float(on_metrics.get("missed_share") or 1.0) <= 0.01,
        "off_gate01_echo_p99_lt_10ms": int(off_metrics.get("echo_p99_ns") or 99_000_000) < 10_000_000,
        "on_gate01_echo_p99_lt_10ms": int(on_metrics.get("echo_p99_ns") or 99_000_000) < 10_000_000,
    }


# -------------------------------------------------------------------------------------------------
# Host & QEMU runtime helpers
# -------------------------------------------------------------------------------------------------
def _host_cpu_burn_worker(cpu_id: int, duration_s: float) -> None:
    try:
        os.sched_setaffinity(0, {cpu_id})
    except (AttributeError, OSError):
        pass
    end = time.perf_counter() + duration_s
    acc = 1
    while time.perf_counter() < end:
        for _ in range(2000):
            acc = (acc * 1103515245 + 12345) & 0x7FFFFFFF


def induce_host_cfs_vcpu_steal(qemu_pid: int, duration_s: float = 1.2) -> Record:
    """Create authentic Linux CFS host-scheduler vCPU steal without SIGSTOP or QMP stop."""
    task_dir = Path(f"/proc/{qemu_pid}/task")
    saved_aff: dict[int, set[int]] = {}
    target_cpu = 0
    try:
        avail = sorted(os.sched_getaffinity(0))
        if avail:
            target_cpu = avail[0]
        if task_dir.is_dir():
            for entry in task_dir.iterdir():
                if entry.name.isdigit():
                    tid = int(entry.name)
                    try:
                        saved_aff[tid] = os.sched_getaffinity(tid)
                        os.sched_setaffinity(tid, {target_cpu})
                    except OSError:
                        pass

        workers = [
            multiprocessing.Process(target=_host_cpu_burn_worker, args=(target_cpu, duration_s))
            for _ in range(20)
        ]
        t0 = time.monotonic()
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=duration_s + 3.0)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    finally:
        for tid, aff in saved_aff.items():
            try:
                os.sched_setaffinity(tid, aff)
            except OSError:
                pass
    return {
        "method": "linux_cfs_cpu_oversubscription_no_sigstop_no_qmp_stop",
        "target_host_cpu": target_cpu,
        "pinned_qemu_threads": len(saved_aff),
        "workers": 20,
        "duration_ms_host": elapsed_ms,
    }


def run_traceprinter(kev_path: Path, required_names: tuple[str, ...]) -> tuple[dict[str, bool], Record]:
    if not kev_path.is_file():
        return {"kev_file_exists": False}, {"error": f"missing {kev_path.name}"}
    cmd = f"source ~/qnx800/qnxsdp-env.sh >/dev/null && traceprinter -f {kev_path}"
    tp = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, errors="replace")
    checks, info = check_traceprinter_result(tp.returncode, tp.stdout, tp.stderr, required_names)
    info["kev_file"] = kev_path.name
    info["kev_bytes"] = kev_path.stat().st_size
    return checks, info


def read_host_ktrace_hdr(shm_path: str) -> Record | None:
    try:
        with open(shm_path, "rb") as fh:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                return host_ktrace.read_ktrace_hdr(mm)
            finally:
                mm.close()
    except OSError:
        return None


def zero_v1_header_only(shm_path: str) -> None:
    with open(shm_path, "r+b") as fh:
        mm = mmap.mmap(fh.fileno(), 0)
        try:
            mm[0 : abi.OFF_EVRING] = bytes(abi.OFF_EVRING)
        finally:
            mm.close()


class BlackBoxSuite(kh.Kh):
    def bring_up_bb(self, boot: str, *, with_kicker: bool = True, kicker_extra: str = "") -> Record:
        c = self.console
        mark = c.size()
        self.sh(f"./wdt-i6300esb -v -u {kh.K_UID} -g {kh.K_GID} &")
        c.wait_for(r'"src":"wdt-i6300esb","event":"boot_cause"[^\n]*\}', mark, 15.0)
        self.sh(f"./devp-ivshmem -T -v -g {kh.SHARED_GID} &")
        c.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.4)
        if with_kicker:
            self.sh("./ham &")
            time.sleep(1.0)
            extra = f" {kicker_extra}" if kicker_extra else ""
            cmd = (
                f"./kicker -u {kh.K_UID} -g {kh.SHARED_GID} -c {kh.F_UID}{extra} "
                f"> /tmp/kicker-{boot}.out 2>&1 &"
            )
            self.sh(cmd)
            time.sleep(0.5)
        text = c.text(mark)
        return {
            "console": text,
            "wdt_boot_cause": last_event(text, "wdt-i6300esb", "boot_cause"),
        }

    def run_tetherctl_json(self, subcmd: str, event_name: str) -> tuple[Record, str, int]:
        out, rc = self.sh(f"./tetherctl {subcmd}")
        return parse_jsonl_event(out, "tetherctl", event_name), out, rc

    def count_driver_threads(self) -> tuple[int, str]:
        pids = self.pid_of("devp-ivshmem")
        if not pids:
            return 0, ""
        pid = pids[-1]
        out, _ = self.sh(f"pidin -p {pid}")
        tlines = [ln for ln in out.splitlines() if re.match(rf"^\s*{pid}\s+\d+\s+", ln)]
        return len(tlines), out

    def measure_500hz_echo(self, with_ktrace: bool, pub_s: int = 12, echo_s: int = 16) -> Record:
        self.sh(f"{kh.SLAY} -s TERM devp-ivshmem 2>/dev/null || true")
        time.sleep(0.4)
        zero_v1_header_only(self.shm)
        flag = " -T" if with_ktrace else ""
        mark = self.console.size()
        self.sh(f"./devp-ivshmem{flag} -v -g {kh.SHARED_GID} &")
        self.console.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.3)

        n_threads, pidin_out = self.count_driver_threads()

        # Start guest echo first, nest host 500 Hz publisher inside it (run_devp_qemu.py step 4 rule).
        echo_mark = self.console.size()
        self.console.send(f"./tetherctl echo -s {echo_s} -r 50 > /tmp/echo-ab.json &\n")
        time.sleep(1.0)
        pub = subprocess.Popen(
            [
                sys.executable,
                str(PUBLISHER),
                "--shm",
                self.shm,
                "--period-us",
                "2000",
                "--seconds",
                str(pub_s),
            ],
            cwd=REPO,
            stdout=subprocess.PIPE,
            text=True,
        )
        pub_stdout, _ = pub.communicate(timeout=pub_s + 20)
        time.sleep(max(1.0, float(echo_s - pub_s) + 1.0))
        echo_out, _ = self.sh("cat /tmp/echo-ab.json")
        stats_rec, _, _ = self.run_tetherctl_json("stats", "stats")
        _ = echo_mark

        pub_rec: Record = {}
        for ln in (pub_stdout or "").splitlines():
            ln_s = ln.strip()
            if ln_s.startswith("{") and ln_s.endswith("}"):
                try:
                    pub_rec = json.loads(ln_s)
                except json.JSONDecodeError:
                    pass
        echo_rec = last_event(echo_out, "tetherctl", "echo")

        written = int(pub_rec.get("frames_written") or 0)
        echoed = int(pub_rec.get("frames_echoed") or 0)
        dur_s = float(pub_rec.get("elapsed_s") or pub_s)
        missed_share = ((written - echoed) / written) if written > 0 else 1.0
        rate_hz = (echoed / dur_s) if dur_s > 0 else 0.0

        return {
            "ktrace_enabled": with_ktrace,
            "driver_threads": n_threads,
            "user_reader_threads": max(0, n_threads - 1),
            "frames_written": written,
            "frames_echoed": echoed,
            "missed_share": round(missed_share, 6),
            "rate_hz": round(rate_hz, 2),
            "host_rtt_us": pub_rec.get("rtt_us"),
            "echo_p50_ns": echo_rec.get("answer_gap_p50_ns_le"),
            "echo_p99_ns": echo_rec.get("answer_gap_p99_ns_le"),
            "echo_max_ns": echo_rec.get("answer_gap_max_ns"),
            "driver_tick_late_max_ns": stats_rec.get("tick_late_max_ns"),
            "pidin_excerpt": "\n".join(pidin_out.splitlines()[:8]),
        }


def execute(args: argparse.Namespace) -> Record:
    import mujoco  # fail fast if host Python lacks MuJoCo

    raw_dir = Path(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    for stale in (
        args.qmp,
        args.shm,
        str(raw_dir / "watchdog-bite.kev"),
        str(raw_dir / "watchdog-bite-2.kev"),
        str(raw_dir / "watchdog-bite-3.kev"),
    ):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as fh:
        fh.truncate(4 * 1024 * 1024)

    def git(*cmd: str) -> str:
        return subprocess.run(
            ["git", "-C", str(REPO), *cmd], capture_output=True, text=True
        ).stdout.strip()

    image = Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image"))
    fresh = REPO / "build" / "image-blackbox"
    fcq.fresh_image(image, fresh)

    code = {
        "commit": git("rev-parse", "--short", "HEAD"),
        "uncommitted_changes_in_sources": git(
            "status", "--porcelain", "--", "apps", "drivers", "include", "tools", "scripts", "host"
        ),
        **{
            "sha256_" + p.name: sha256(p)
            for p in (
                REPO / "drivers" / "devp-ivshmem" / "devp-ivshmem",
                REPO / "tools" / "tetherctl" / "tetherctl",
                REPO / "drivers" / "wdt-i6300esb" / "wdt-i6300esb",
                REPO / "apps" / "kicker" / "kicker",
                REPO / "apps" / "flightctl" / "flightctl",
                REPO / "apps" / "seu-inject" / "seu-inject",
            )
        },
    }
    qemu_version = subprocess.run(
        ["qemu-system-x86_64", "--version"], check=True, capture_output=True, text=True
    ).stdout.splitlines()[0]

    env = dict(
        os.environ,
        TETHER_QMP=args.qmp,
        TETHER_SHM=args.shm,
        TETHER_SHM_SIZE="4M",
        TETHER_IMAGE_DIR=str(fresh),
    )
    started_utc = dt.datetime.now(dt.timezone.utc)
    t0_wall, t0_mono = time.time(), time.monotonic()
    proc = subprocess.Popen(
        [str(REPO / "scripts" / "run-qemu.sh")],
        cwd=REPO,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    console = kh.TimedConsole(proc)
    r = BlackBoxSuite(console, args.boot_timeout, args.shm, raw_dir, args.qmp)
    scenarios: dict[str, Record] = {}
    aborted: str | None = None
    sim_out: Record = {"records": [], "stalls": [], "gaps": [], "trace_info": {}}
    sim_closed = False

    try:
        if console.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
            raise RuntimeError("boot 1 timed out")
        console.send("\n")
        time.sleep(1.0)
        r.guest["uname"] = r.sh("uname -a")[0]
        r.sh("cd /system/bin")

        # ---- BOOT 1: Scenario 1 (STALL-01 dual-vCPU max-FIFO freeze) ----
        sim = r.new_sim()
        r.bring_up_bb("1")
        m_fc1 = r.start_fc("1")
        sim.wait_ev("flightctl", "START", 30.0, m_fc1)
        sim.wait_esc_guest(60.0, m_fc1)
        time.sleep(3.0)

        m_stall = sim.mark()
        c_stall = console.size()
        console.send("./seu-inject stall -d 3000\n")
        wd1 = sim.wait_ev("qmp", "WATCHDOG", 10.0, m_stall)
        host_bb1 = sim.wait_ev("sim-bridge", "HOST_BLACKBOX_AUTOPSY", 5.0, m_stall)
        rst1 = sim.wait_ev("qmp", "RESET", 10.0, m_stall)
        r.bites.append(
            {
                "scenario": "1",
                "t_watchdog_host_ns": (wd1 or {}).get("t_mono_ns"),
                "t_reset_host_ns": (rst1 or {}).get("t_mono_ns"),
            }
        )
        if not (rst1 and r.wait_boot(c_stall)):
            raise RuntimeError("boot 2 did not complete after STALL-01 bite")

        # ---- BOOT 2: Corroborate Scenario 1 + Scenario 4 (Neg Control) + Scenario 5 (PAUSE-01) + Scenario 2 (KD-01) ----
        m_b2 = sim.mark()
        b2_info = r.bring_up_bb("2")
        guest_ev1 = sim.wait_ev("devp-ivshmem", "WATCHDOG_AUTOPSY", 5.0, m_b2)
        aut1, _, _ = r.run_tetherctl_json("autopsy", "autopsy")
        dump1, _, _ = r.run_tetherctl_json("dump-kev /tmp/stall-frozen.kev frozen", "dump_kev")
        tp1_checks, tp1_info = run_traceprinter(
            raw_dir / "watchdog-bite.kev",
            ("seu-inject", "kicker", "flightctl", "devp-ivshmem", "wdt-i6300esb"),
        )
        stats_now = sim.stats() or {}
        s1_checks = check_scenario_1_stall(
            host_bb1,
            aut1,
            guest_ev1,
            dump1,
            tp1_checks,
            int(stats_now.get("evring_bad_json") or 0),
        )
        scenarios["1"] = {
            "title": SCENARIO_TITLES["1"],
            "result": "pass" if all(s1_checks.values()) else "fail",
            "checks": s1_checks,
            "host_qmp_autopsy": host_bb1,
            "guest_tetherctl_autopsy": aut1.get("watchdog"),
            "guest_dump_kev": dump1,
            "boot_2_wdt_boot_cause": b2_info["wdt_boot_cause"],
            "traceprinter": tp1_info,
        }

        # Start flightctl in Boot 2 and reach GUEST hover for Scenarios 4, 5, and 2.
        m_fc2 = r.start_fc("2")
        sim.wait_ev("flightctl", "START", 30.0, m_fc2)
        sim.wait_esc_guest(90.0, m_fc2)
        time.sleep(2.0)

        # ---- Scenario 4: Negative Control (same-boot slay -s KILL devp-ivshmem) ----
        hdr_before = read_host_ktrace_hdr(args.shm)
        if hdr_before is not None:
            hdr_before = {k: v for k, v in hdr_before.items() if k != "pids"}
        m_neg = sim.mark()
        r.sh(f"{kh.SLAY} -s KILL devp-ivshmem")
        time.sleep(0.5)
        c_neg = console.size()
        r.sh(f"./devp-ivshmem -T -v -g {kh.SHARED_GID} &")
        console.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', c_neg, 15.0)
        resumed = sim.wait_ev("flightctl", "DATA_RESUMED", 10.0, m_neg)
        r.wait_guest_mode(30.0)
        time.sleep(1.0)
        neg_window = sim.records()[m_neg:]
        false_autopsies = kh.evs(neg_window, "devp-ivshmem", "WATCHDOG_AUTOPSY")
        hdr_after = read_host_ktrace_hdr(args.shm)
        if hdr_after is not None:
            hdr_after = {k: v for k, v in hdr_after.items() if k != "pids"}
        aut_after_neg, _, _ = r.run_tetherctl_json("autopsy", "autopsy")
        s4_checks = check_scenario_4_negative_control(
            hdr_before, hdr_after, false_autopsies, aut_after_neg, bool(resumed)
        )
        scenarios["4"] = {
            "title": SCENARIO_TITLES["4"],
            "result": "pass" if all(s4_checks.values()) else "fail",
            "checks": s4_checks,
            "hdr_before": hdr_before,
            "hdr_after": hdr_after,
            "false_watchdog_autopsies": len(false_autopsies),
            "flightctl_data_resumed": bool(resumed),
            "preserved_frozen_verdict": (aut_after_neg.get("watchdog") or {}).get("verdict"),
        }

        # ---- Scenario 5: PAUSE-01 Empirical Closure (< 60 us scan) ----
        snap_guest, _, _ = r.run_tetherctl_json("snap-pause", "snap_pause")
        natural_pauses = kh.evs(sim.records(), "devp-ivshmem", "PAUSE_AUTOPSY")
        m_steal = sim.mark()
        steal_stimulus = induce_host_cfs_vcpu_steal(proc.pid, duration_s=1.2)
        steal_ev = sim.wait_ev("devp-ivshmem", "PAUSE_AUTOPSY", 5.0, m_steal)
        if not steal_ev or steal_ev.get("verdict") != "HYPERVISOR_VCPU_STEAL":
            # Retry once with 1.8 s window if cooldown or first CFS slice landed between ticks.
            time.sleep(1.1)
            m_steal2 = sim.mark()
            steal_stimulus = induce_host_cfs_vcpu_steal(proc.pid, duration_s=1.8)
            steal_ev2 = sim.wait_ev("devp-ivshmem", "PAUSE_AUTOPSY", 5.0, m_steal2)
            if steal_ev2:
                steal_ev = steal_ev2
        aut_after_steal, _, _ = r.run_tetherctl_json("autopsy", "autopsy")
        steal_pause_rep = aut_after_steal.get("pause") or {}
        s5_checks = check_scenario_5_pause01(snap_guest, steal_ev, steal_pause_rep)
        scenarios["5"] = {
            "title": SCENARIO_TITLES["5"],
            "result": "pass" if all(s5_checks.values()) else "fail",
            "checks": s5_checks,
            "natural_pause_autopsies_observed_before_stimulus": len(natural_pauses),
            "guest_activity_snap_pause": snap_guest.get("pause"),
            "host_cfs_steal_stimulus": steal_stimulus,
            "hypervisor_steal_evring_event": steal_ev,
            "hypervisor_steal_bar2_report": steal_pause_rep,
        }

        # ---- Scenario 2: KD-01 Supervisor Kill (slay -s KILL kicker) ----
        r.wait_guest_mode(30.0)
        time.sleep(2.0)
        m_kd = sim.mark()
        c_kd = console.size()
        r.sh(f"{kh.SLAY} -s KILL kicker")
        wd2 = sim.wait_ev("qmp", "WATCHDOG", 8.0, m_kd)
        host_bb2 = sim.wait_ev("sim-bridge", "HOST_BLACKBOX_AUTOPSY", 5.0, m_kd)
        rst2 = sim.wait_ev("qmp", "RESET", 8.0, m_kd)
        r.bites.append(
            {
                "scenario": "2",
                "t_watchdog_host_ns": (wd2 or {}).get("t_mono_ns"),
                "t_reset_host_ns": (rst2 or {}).get("t_mono_ns"),
            }
        )
        if not (rst2 and r.wait_boot(c_kd)):
            raise RuntimeError("boot 3 did not complete after KD-01 bite")

        # ---- BOOT 3: Corroborate Scenario 2 + Scenario 3 (Restart Storm) ----
        m_b3 = sim.mark()
        r.bring_up_bb("3")
        sim.wait_ev("devp-ivshmem", "WATCHDOG_AUTOPSY", 5.0, m_b3)
        aut2, _, _ = r.run_tetherctl_json("autopsy", "autopsy")
        tp2_checks, tp2_info = run_traceprinter(
            raw_dir / "watchdog-bite-2.kev",
            ("kicker", "flightctl"),
        )
        s2_checks = check_scenario_2_kd01(host_bb2, aut2, tp2_checks)
        scenarios["2"] = {
            "title": SCENARIO_TITLES["2"],
            "result": "pass" if all(s2_checks.values()) else "fail",
            "checks": s2_checks,
            "host_qmp_autopsy": host_bb2,
            "guest_tetherctl_autopsy": aut2.get("watchdog"),
            "traceprinter": tp2_info,
        }

        # Start flightctl in Boot 3, reach GUEST hover, then inject 4 rapid crashes -> too_many_recoveries!
        m_fc3 = r.start_fc("3")
        sim.wait_ev("flightctl", "START", 30.0, m_fc3)
        sim.wait_esc_guest(90.0, m_fc3)
        time.sleep(2.0)

        m_storm = sim.mark()
        c_storm = console.size()
        storm_injections = []
        t_s0 = time.monotonic_ns()
        for idx, fid in enumerate((301, 302, 303, 304)):
            fcq.sleep_until(t_s0 + idx * 450_000_000)
            res, _att, _txt = r.inject("crash", fid, retry_s=1.0)
            storm_injections.append({"fault_id": fid, "ok": res.get("ok")})

        withheld = sim.wait_ev("kicker", "KICKS_WITHHELD", 8.0, m_storm)
        wd3 = sim.wait_ev("qmp", "WATCHDOG", 8.0, m_storm)
        host_bb3 = sim.wait_ev("sim-bridge", "HOST_BLACKBOX_AUTOPSY", 5.0, m_storm)
        rst3 = sim.wait_ev("qmp", "RESET", 8.0, m_storm)
        r.bites.append(
            {
                "scenario": "3",
                "t_watchdog_host_ns": (wd3 or {}).get("t_mono_ns"),
                "t_reset_host_ns": (rst3 or {}).get("t_mono_ns"),
            }
        )
        if not (rst3 and r.wait_boot(c_storm)):
            raise RuntimeError("boot 4 did not complete after RESTART_STORM bite")

        # ---- BOOT 4: Corroborate Scenario 3 + Scenario 6 (500 Hz Overhead A/B, watchdog unarmed) ----
        r.bring_up_bb("4", with_kicker=False)
        aut3, _, _ = r.run_tetherctl_json("autopsy", "autopsy")
        tp3_checks, tp3_info = run_traceprinter(
            raw_dir / "watchdog-bite-3.kev",
            ("flightctl", "kicker"),
        )
        s3_checks = check_scenario_3_restart_storm(host_bb3, aut3, withheld, tp3_checks)
        scenarios["3"] = {
            "title": SCENARIO_TITLES["3"],
            "result": "pass" if all(s3_checks.values()) else "fail",
            "checks": s3_checks,
            "injections": storm_injections,
            "kicker_kicks_withheld": withheld,
            "host_qmp_autopsy": host_bb3,
            "guest_tetherctl_autopsy": aut3.get("watchdog"),
            "traceprinter": tp3_info,
        }

        # Close sim_bridge cleanly before Scenario 6 runs shm_pingpong.py on args.shm.
        sim_out = kh.finish_sim(r)
        sim_closed = True
        time.sleep(0.5)

        off_ab = r.measure_500hz_echo(with_ktrace=False, pub_s=12, echo_s=16)
        on_ab = r.measure_500hz_echo(with_ktrace=True, pub_s=12, echo_s=16)
        s6_checks = check_scenario_6_overhead_ab(off_ab, on_ab)

        off_rtt = off_ab.get("host_rtt_us") or {}
        on_rtt = on_ab.get("host_rtt_us") or {}
        rtt_delta = {
            "p50_us_delta": (
                round(float(on_rtt["p50"]) - float(off_rtt["p50"]), 2)
                if off_rtt.get("p50") is not None and on_rtt.get("p50") is not None
                else None
            ),
            "p99_us_delta": (
                round(float(on_rtt["p99"]) - float(off_rtt["p99"]), 2)
                if off_rtt.get("p99") is not None and on_rtt.get("p99") is not None
                else None
            ),
            "echo_p50_ns_delta": (
                int(on_ab["echo_p50_ns"]) - int(off_ab["echo_p50_ns"])
                if off_ab.get("echo_p50_ns") is not None and on_ab.get("echo_p50_ns") is not None
                else None
            ),
            "echo_p99_ns_delta": (
                int(on_ab["echo_p99_ns"]) - int(off_ab["echo_p99_ns"])
                if off_ab.get("echo_p99_ns") is not None and on_ab.get("echo_p99_ns") is not None
                else None
            ),
        }
        scenarios["6"] = {
            "title": SCENARIO_TITLES["6"],
            "result": "pass" if all(s6_checks.values()) else "fail",
            "checks": s6_checks,
            "ktrace_off": off_ab,
            "ktrace_on": on_ab,
            "delta_on_minus_off": rtt_delta,
        }

    except Exception as exc:  # noqa: BLE001
        aborted = f"{type(exc).__name__}: {exc}"
        print(f"aborted: {aborted}", file=sys.stderr, flush=True)
    finally:
        if not sim_closed:
            sim_out = kh.finish_sim(r)
        try:
            console.send("\x01x")
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        (raw_dir / "blackbox-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
        for leftover in (args.shm, args.qmp):
            if os.path.exists(leftover):
                os.unlink(leftover)

    for sid in SCENARIO_ORDER:
        if sid not in scenarios:
            scenarios[sid] = {
                "title": SCENARIO_TITLES[sid],
                "result": "not run",
                "why": aborted or "not reached",
            }

    passed = sum(1 for sid in SCENARIO_ORDER if scenarios[sid]["result"] == "pass")
    return {
        "suite": "TETHER BlackBox (devp-ivshmem -T) 6-scenario QEMU verification & benchmark",
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "mujoco_version": mujoco.__version__,
        "guest_uname": r.guest.get("uname", ""),
        "code": code,
        "pass_rules": "docs/decisions.md BLACKBOX-01 (fixed before the run)",
        "timing_note": (
            "QEMU/KVM nested in WSL2; comparisons only; single clock per number (CLOCK-01): "
            "'host' = host monotonic/perf_counter, 'guest' = QNX CLOCK_MONOTONIC, "
            "'guest_tsc' = QNX RDTSC / SYSPAGE_ENTRY(qtime)->cycles_per_sec"
        ),
        "run": {
            "started_utc": started_utc.isoformat(timespec="seconds"),
            "ended_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "wall_clock_s": round(time.time() - t0_wall, 1),
            "monotonic_s": round(time.monotonic() - t0_mono, 1),
        },
        "passed": f"{passed} of {len(SCENARIO_ORDER)}",
        "summary": {sid: scenarios[sid]["result"] for sid in SCENARIO_ORDER},
        "aborted": aborted,
        "vm_stalls_over_100_ms": sim_out.get("stalls", []),
        "scenarios": {sid: scenarios[sid] for sid in SCENARIO_ORDER},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default=str(DEFAULT_JSON), help="output result JSON path")
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR), help="raw logs / .kev directory")
    parser.add_argument("--shm", default="/dev/shm/tether-blackbox", help="ivshmem backing file")
    parser.add_argument("--qmp", default="/tmp/tether-blackbox-qmp.sock", help="QMP unix socket")
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--sdp-version", default="8.0.6")
    parser.add_argument("--label", default="QEMU/KVM nested in WSL2")
    args = parser.parse_args(argv)

    res = execute(args)
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(f"blackbox-qemu: {res['passed']} -> {out_path}", flush=True)
    for sid in SCENARIO_ORDER:
        print(f"  [{sid}] {res['summary'][sid]}: {SCENARIO_TITLES[sid]}", flush=True)
    return 0 if res["passed"] == f"{len(SCENARIO_ORDER)} of {len(SCENARIO_ORDER)}" else 1


if __name__ == "__main__":
    sys.exit(main())
