#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Automated 5-scenario QEMU verification & benchmark suite for TETHER LinkGuard.

Executes all 5 pre-registered scenarios of docs/decisions.md LINKGUARD-01 in QEMU/KVM (WSL2) and
writes results/linkguard-qemu.json (plus raw transcripts in results/raw/):

  1  Calm-hover PCI driver crash (`slay -s SEGV devp-ivshmem` under `-T -H`, `flightctl -H -L`,
     `kicker -L`) -> LEAST_PRIV ok, HAM CONDDEATH respawns devp-ivshmem, flightctl DATA_RESUMED
     with stale_ms < 50 without restarting, host ESC stays GUEST (safe_entries == 0,
     max_stale_ms < 100 ms), 0 false WATCHDOG_AUTOPSY events (same_boot_restarts increments).
  2  Crosswind PCI driver crash (`slay -s KILL devp-ivshmem` under active 2.0 N lateral wind push)
     -> devp-ivshmem respawns, DATA_RESUMED stale_ms < 50, host ESC stays GUEST (safe_entries == 0,
     0 esc_cmd_stale), post-crash altitude z_min >= 0.90 m, max_tilt_deg < 20.0, stabilizing near
     (0, 0, 1) m.
  3  Post-driver-crash Tier-2 `kicker -L` hot-heal (`seu-inject once -f hang` without restarting
     kicker) -> kicker detects HANG (tier == 2), reopens /dev/tether0, SAFE_REQ_SET ok:true
     (errno 0), kills flightctl, HAM respawns flightctl, RECOVERED + SAFE_REQ_CLEARED ok:true,
     host ESC completes in-air hand-back (handbacks >= 1, returns to GUEST), 0 QMP WATCHDOG.
  4  Orderly SIGTERM detach negative control (`slay -s TERM devp-ivshmem`) -> `devp-ivshmem -H`
     detaches from HAM before exiting and does NOT respawn (0 processes 500 ms later).
  5  Sub-Tick `-S` 500 Hz A/B (`devp-ivshmem -H` 1 ms tick wheel vs `devp-ivshmem -H -S` 500 us
     TIMER_TOLERANCE(10 us) + TIMER_PRECISE, 12 s each) -> both pass GATE-01 (rate_hz >= 495.0,
     missed_share <= 0.01, echo_p99_ns < 10_000_000), -S ticks >= 1.8x non--S ticks, recording
     guest echo_p50_ns, echo_p99_ns, and tick_late_max_ns.

All guest/VM timings are labelled "QEMU/KVM nested in WSL2" and obey the single-clock rule (CLOCK-01).
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import datetime as dt
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

REPO = Path(__file__).resolve().parents[2]
for sub in (
    ("apps", "kicker", "test"),
    ("tools", "wdtctl"),
    ("tools", "blackbox"),
    ("host", "bridge"),
):
    p = str(REPO.joinpath(*sub))
    if p not in sys.path:
        sys.path.insert(0, p)

import run_blackbox_qemu as bb  # noqa: E402
import run_kh_qemu as kh  # noqa: E402
from run_wdt_qemu import last_event, sha256  # noqa: E402

fcq = kh.fcq
Record = dict[str, Any]

PUBLISHER = REPO / "tools" / "killtest" / "shm_pingpong.py"
DEFAULT_JSON = REPO / "results" / "linkguard-qemu.json"
DEFAULT_RAW_DIR = REPO / "results" / "raw"

SCENARIO_ORDER = ("1", "2", "3", "4", "5")
SCENARIO_TITLES = {
    "1": "Calm-hover PCI driver crash (SIGSEGV): <50ms zero-backoff reopen, 0 ESC safe entries",
    "2": "Crosswind PCI driver crash (SIGKILL under 2.0 N push): z_min >= 0.90m, tilt < 20deg",
    "3": "Post-driver-crash Tier-2 kicker -L hot-heal: reopen /dev/tether0, in-air hand-back",
    "4": "Orderly SIGTERM detach negative control: devp-ivshmem -H detaches and does not respawn",
    "5": "Sub-Tick -S 500 Hz A/B (-H vs -H -S): GATE-01 compliance and >= 1.8x tick rate",
}


# -------------------------------------------------------------------------------------------------
# Pure trajectory & check helpers (unit-tested without QEMU or QNX SDP)
# -------------------------------------------------------------------------------------------------
def qpos_tilt_deg(qpos: Sequence[float]) -> float:
    """Compute tilt angle in degrees between body +z and world +z from MuJoCo qpos."""
    if len(qpos) < 7:
        raise ValueError(f"qpos must have >= 7 elements, got {len(qpos)}")
    qw, qx, qy, qz = float(qpos[3]), float(qpos[4]), float(qpos[5]), float(qpos[6])
    norm2 = qw * qw + qx * qx + qy * qy + qz * qz
    if norm2 <= 0.0:
        return 0.0
    cos_tilt = max(-1.0, min(1.0, 1.0 - 2.0 * (qx * qx + qy * qy) / norm2))
    return math.degrees(math.acos(cos_tilt))


def compute_traj_window_metrics(
    traj_rows: list[Record],
    sim_start_ns: int,
    sim_end_ns: int,
    ref_pos: tuple[float, float, float] = (0.0, 0.0, 1.0),
) -> Record:
    """Summarize z_min, max_tilt_deg, and final position across [sim_start_ns, sim_end_ns]."""
    win = [
        r
        for r in traj_rows
        if sim_start_ns <= int(r.get("sim_time_ns") or -1) <= sim_end_ns and len(r.get("qpos") or []) >= 7
    ]
    if not win:
        return {
            "samples": 0,
            "z_min": None,
            "z_sag_max_m": None,
            "max_tilt_deg": None,
            "final_pos": None,
            "final_dist_to_ref_m": None,
        }
    zs = [float(r["qpos"][2]) for r in win]
    tilts = [qpos_tilt_deg(r["qpos"]) for r in win]
    final_q = [float(x) for x in win[-1]["qpos"][:3]]
    z_min = min(zs)
    return {
        "samples": len(win),
        "z_min": round(z_min, 4),
        "z_sag_max_m": round(max(0.0, ref_pos[2] - z_min), 4),
        "max_tilt_deg": round(max(tilts), 3),
        "final_pos": [round(x, 4) for x in final_q],
        "final_dist_to_ref_m": round(math.dist(final_q, ref_pos), 4),
    }


def check_scenario_1_calm_crash(
    fc_lp: Record,
    kicker_lp: Record,
    devp_pid_before: int | None,
    devp_pid_after: int | None,
    fc_pid_before: int | None,
    fc_pid_after: int | None,
    data_resumed: Record,
    stats_before: Record,
    stats_after: Record,
    false_watchdog_autopsies: list[Record],
    qmp_watchdogs: list[Record],
    hdr_before: Record | None,
    hdr_after: Record | None,
) -> dict[str, bool]:
    return {
        "flightctl_least_priv_ok_io1_wdt13": (
            fc_lp.get("ok") is True and fc_lp.get("io_errno") == 1 and fc_lp.get("wdt_errno") == 13
        ),
        "kicker_least_priv_ok_io1": kicker_lp.get("ok") is True and kicker_lp.get("io_errno") == 1,
        "devp_ivshmem_respawned_new_pid": (
            devp_pid_before is not None and devp_pid_after is not None and devp_pid_after != devp_pid_before
        ),
        "flightctl_did_not_restart": fc_pid_before is not None and fc_pid_after == fc_pid_before,
        "flightctl_data_resumed_stale_lt_50ms": (
            bool(data_resumed)
            and data_resumed.get("stale_ms") is not None
            and int(data_resumed["stale_ms"]) < 50
        ),
        "host_esc_stayed_guest_safe_entries_0": (
            stats_after.get("mode") == "GUEST"
            and int(stats_before.get("safe_entries", -1)) == 0
            and int(stats_after.get("safe_entries", -1)) == 0
        ),
        "host_esc_max_stale_lt_100ms": (
            stats_after.get("max_stale_ms") is not None and float(stats_after["max_stale_ms"]) < 100.0
        ),
        "zero_false_watchdog_autopsies": len(false_watchdog_autopsies) == 0,
        "zero_qmp_watchdogs": len(qmp_watchdogs) == 0,
        "ktrace_same_boot_restarts_incremented": (
            hdr_before is not None
            and hdr_after is not None
            and hdr_after.get("boot_nonce") == hdr_before.get("boot_nonce")
            and int(hdr_after.get("same_boot_restarts") or 0)
            == int(hdr_before.get("same_boot_restarts") or 0) + 1
        ),
    }


def check_scenario_2_crosswind_crash(
    wind_push_ev: Record,
    devp_pid_before: int | None,
    devp_pid_after: int | None,
    fc_pid_before: int | None,
    fc_pid_after: int | None,
    data_resumed: Record,
    stats_before: Record,
    stats_after: Record,
    esc_safe_events: list[Record],
    qmp_watchdogs: list[Record],
    traj_metrics: Record,
) -> dict[str, bool]:
    force = wind_push_ev.get("force") or [0.0, 0.0, 0.0]
    lat_force = math.hypot(float(force[0]), float(force[1])) if len(force) >= 2 else 0.0
    return {
        "wind_push_2n_active": bool(wind_push_ev) and abs(lat_force - 2.0) < 1e-6,
        "devp_ivshmem_respawned_new_pid": (
            devp_pid_before is not None and devp_pid_after is not None and devp_pid_after != devp_pid_before
        ),
        "flightctl_did_not_restart": fc_pid_before is not None and fc_pid_after == fc_pid_before,
        "flightctl_data_resumed_stale_lt_50ms": (
            bool(data_resumed)
            and data_resumed.get("stale_ms") is not None
            and int(data_resumed["stale_ms"]) < 50
        ),
        "host_esc_stayed_guest_zero_safe_zero_stale": (
            stats_after.get("mode") == "GUEST"
            and int(stats_before.get("safe_entries", -1)) == 0
            and int(stats_after.get("safe_entries", -1)) == 0
            and len(esc_safe_events) == 0
        ),
        "zero_qmp_watchdogs": len(qmp_watchdogs) == 0,
        "post_crash_z_min_ge_0_90m": (
            int(traj_metrics.get("samples") or 0) > 0
            and traj_metrics.get("z_min") is not None
            and float(traj_metrics["z_min"]) >= 0.90
        ),
        "post_crash_max_tilt_lt_20deg": (
            int(traj_metrics.get("samples") or 0) > 0
            and traj_metrics.get("max_tilt_deg") is not None
            and float(traj_metrics["max_tilt_deg"]) < 20.0
        ),
        "stabilized_near_0_0_1m": (
            traj_metrics.get("final_dist_to_ref_m") is not None
            and float(traj_metrics["final_dist_to_ref_m"]) < 0.25
        ),
    }


def check_scenario_3_kicker_hot_heal(
    kicker_pid_before: int | None,
    kicker_pid_after: int | None,
    hang_ev: Record,
    safe_set_ev: Record,
    kill_ev: Record,
    fc_start_new: Record,
    fc_pid_before: int | None,
    rec_ev: Record,
    safe_clr_ev: Record,
    handback_ev: Record,
    stats_before: Record,
    stats_after: Record,
    qmp_watchdogs: list[Record],
) -> dict[str, bool]:
    return {
        "kicker_not_restarted": kicker_pid_before is not None and kicker_pid_after == kicker_pid_before,
        "kicker_detected_hang_tier2": bool(hang_ev) and hang_ev.get("tier") == 2,
        "safe_req_set_ok_errno_0": (
            bool(safe_set_ev) and safe_set_ev.get("ok") is True and safe_set_ev.get("errno") == 0
        ),
        "ctl_kill_req_ok": bool(kill_ev) and kill_ev.get("ok") is True,
        "ham_respawned_flightctl_new_pid": (
            bool(fc_start_new) and fc_start_new.get("pid") not in (None, fc_pid_before)
        ),
        "kicker_recovered_and_safe_req_cleared_ok": (
            bool(rec_ev)
            and bool(safe_clr_ev)
            and safe_clr_ev.get("ok") is True
            and safe_clr_ev.get("errno") == 0
        ),
        "host_esc_handback_in_air_to_guest": (
            bool(handback_ev)
            and handback_ev.get("reason") in ("handback_in_air", "rearmed_fresh_cmds")
            and int(stats_after.get("handbacks") or 0) >= int(stats_before.get("handbacks") or 0) + 1
            and stats_after.get("mode") == "GUEST"
        ),
        "zero_qmp_watchdogs": len(qmp_watchdogs) == 0,
    }


def check_scenario_4_sigterm_detach(
    pid_before: int | None,
    dev_present_before: bool,
    pids_after_500ms: list[int],
    dev_present_after: bool,
) -> dict[str, bool]:
    return {
        "devp_running_before_sigterm": pid_before is not None and dev_present_before,
        "zero_devp_processes_500ms_after_sigterm": len(pids_after_500ms) == 0,
        "dev_tether0_removed_after_sigterm": not dev_present_after,
    }


def check_scenario_5_subtick_ab(
    std_metrics: Record,
    subtick_metrics: Record,
) -> dict[str, bool]:
    std_ticks = int(std_metrics.get("driver_ticks") or 0)
    sub_ticks = int(subtick_metrics.get("driver_ticks") or 0)
    return {
        "std_gate01_rate_ge_495hz": float(std_metrics.get("rate_hz") or 0.0) >= 495.0,
        "subtick_gate01_rate_ge_495hz": float(subtick_metrics.get("rate_hz") or 0.0) >= 495.0,
        "std_gate01_missed_le_1pct": float(std_metrics.get("missed_share") or 1.0) <= 0.01,
        "subtick_gate01_missed_le_1pct": float(subtick_metrics.get("missed_share") or 1.0) <= 0.01,
        "std_gate01_echo_p99_lt_10ms": int(std_metrics.get("echo_p99_ns") or 99_000_000) < 10_000_000,
        "subtick_gate01_echo_p99_lt_10ms": (
            int(subtick_metrics.get("echo_p99_ns") or 99_000_000) < 10_000_000
        ),
        "subtick_ticks_ge_1_8x_std": std_ticks > 0 and sub_ticks >= 1.8 * std_ticks,
        "echo_p50_p99_and_tick_late_recorded": (
            std_metrics.get("echo_p50_ns") is not None
            and std_metrics.get("echo_p99_ns") is not None
            and std_metrics.get("driver_tick_late_max_ns") is not None
            and subtick_metrics.get("echo_p50_ns") is not None
            and subtick_metrics.get("echo_p99_ns") is not None
            and subtick_metrics.get("driver_tick_late_max_ns") is not None
        ),
    }


# -------------------------------------------------------------------------------------------------
# Host & QEMU runtime helpers
# -------------------------------------------------------------------------------------------------
class LinkGuardSim(kh.KhSim):
    """KhSim subclass with --wind-trigger support for Scenario 2 crosswind injection."""

    def __init__(self, name: str, seconds: float, shm: str, raw_dir: Path, qmp_path: str) -> None:
        base = raw_dir / f"lg-{name}"
        self.name = name
        self.log_path = Path(f"{base}-log.jsonl")
        self.json_path = Path(f"{base}-summary.json")
        self.traj_path = Path(f"{base}-traj.jsonl")
        self.out_path = Path(f"{base}-sim-output.txt")
        self.step_trace_path = Path(f"{base}-steps.bin")
        self.wind_trigger_path = Path(f"{base}-wind.json")
        for p in (
            self.log_path,
            self.json_path,
            self.traj_path,
            self.out_path,
            self.step_trace_path,
            self.wind_trigger_path,
        ):
            p.unlink(missing_ok=True)
        self.args = [
            "--shm",
            shm,
            "--seconds",
            str(seconds),
            "--publish-every",
            "2",
            "--pace",
            "realtime",
            "--qmp",
            f"unix:{qmp_path}",
            "--log",
            str(self.log_path),
            "--json",
            str(self.json_path),
            "--record-traj",
            str(self.traj_path),
            "--record-traj-ms",
            "10",
            "--step-trace",
            str(self.step_trace_path),
            "--wind-trigger",
            str(self.wind_trigger_path),
        ]
        self._records: list[Record] = []
        self._pos, self._partial = 0, b""
        with self.out_path.open("w") as out:
            self.proc = subprocess.Popen(
                [sys.executable, str(kh.fcq.SIM_SCRIPT), *self.args],
                cwd=REPO,
                stdout=out,
                stderr=subprocess.STDOUT,
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
            )


class LinkGuardSuite(bb.BlackBoxSuite):
    def new_lg_sim(self) -> LinkGuardSim:
        sim = LinkGuardSim("run", 3000.0, self.shm, self.raw_dir, self.qmp_path)
        if not sim.wait(lambda r: r.get("event") == "STATS", 60.0):
            raise RuntimeError("the simulator did not start")
        self.sim = sim
        return sim

    def bring_up_linkguard(self) -> Record:
        """Start wdt-i6300esb, ham (BEFORE devp-ivshmem -H), devp-ivshmem -T -H, and kicker -L."""
        c = self.console
        mark = c.size()
        self.sh(f"./wdt-i6300esb -v -u {kh.K_UID} -g {kh.K_GID} &")
        c.wait_for(r'"src":"wdt-i6300esb","event":"boot_cause"[^\n]*\}', mark, 15.0)
        self.sh("./ham &")
        time.sleep(1.0)
        self.sh(f"./devp-ivshmem -T -H -v -g {kh.SHARED_GID} &")
        c.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.4)
        self.sh(
            f"./kicker -L -u {kh.K_UID} -g {kh.SHARED_GID} -c {kh.F_UID} "
            f"> /tmp/kicker-lg.out 2>&1 &"
        )
        time.sleep(0.5)
        text = c.text(mark)
        return {
            "console": text,
            "wdt_boot_cause": last_event(text, "wdt-i6300esb", "boot_cause"),
        }

    def start_fc_linkguard(self, tag: str = "lg") -> int:
        return self.start_fc(tag, "-L")

    def wait_new_pid(self, name: str, old_pid: int | None, timeout_s: float = 5.0) -> int | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            pids = self.pid_of(name)
            for p in pids:
                if p != old_pid:
                    return p
            time.sleep(0.1)
        return None

    def dev_tether_exists(self) -> bool:
        _, rc = self.sh("ls /dev/tether0 >/dev/null 2>&1")
        return str(rc).strip() == "0"

    def measure_subtick_echo(self, subtick: bool, pub_s: int = 12, echo_s: int = 16) -> Record:
        self.sh(f"{kh.SLAY} -s TERM devp-ivshmem 2>/dev/null || true")
        time.sleep(0.5)
        bb.zero_v1_header_only(self.shm)
        flags = "-H -S" if subtick else "-H"
        mark = self.console.size()
        self.sh(f"./devp-ivshmem {flags} -v -g {kh.SHARED_GID} &")
        self.console.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.3)

        n_threads, pidin_out = self.count_driver_threads()
        self.console.send(f"./tetherctl echo -s {echo_s} -r 50 > /tmp/echo-lg-ab.json &\n")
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
        echo_out, _ = self.sh("cat /tmp/echo-lg-ab.json")
        stats_rec, _, _ = self.run_tetherctl_json("stats", "stats")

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
            "subtick_enabled": subtick,
            "flags": flags,
            "driver_threads": n_threads,
            "frames_written": written,
            "frames_echoed": echoed,
            "missed_share": round(missed_share, 6),
            "rate_hz": round(rate_hz, 2),
            "host_rtt_us": pub_rec.get("rtt_us"),
            "echo_p50_ns": echo_rec.get("answer_gap_p50_ns_le"),
            "echo_p99_ns": echo_rec.get("answer_gap_p99_ns_le"),
            "echo_max_ns": echo_rec.get("answer_gap_max_ns"),
            "driver_ticks": stats_rec.get("ticks"),
            "driver_frames": stats_rec.get("frames"),
            "driver_cmds": stats_rec.get("cmds"),
            "driver_tick_late_max_ns": stats_rec.get("tick_late_max_ns"),
            "pidin_excerpt": "\n".join(pidin_out.splitlines()[:6]),
        }


def load_traj_rows(traj_path: Path) -> list[Record]:
    if not traj_path.is_file():
        return []
    rows: list[Record] = []
    for raw_ln in traj_path.read_text(encoding="utf-8").splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "qpos" in obj:
            rows.append(obj)
    return rows


def execute(args: argparse.Namespace) -> Record:
    import mujoco  # fail fast if host Python lacks MuJoCo

    raw_dir = Path(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as fh:
        fh.truncate(4 * 1024 * 1024)

    def git(*cmd: str) -> str:
        return subprocess.run(
            ["git", "-C", str(REPO), *cmd], capture_output=True, text=True
        ).stdout.strip()

    image = Path(os.environ.get("TETHER_IMAGE_DIR", REPO / "build" / "image"))
    fresh = REPO / "build" / "image-linkguard"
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
    r = LinkGuardSuite(console, args.boot_timeout, args.shm, raw_dir, args.qmp)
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

        # ---- BOOT 1: Scenarios 1, 2, and 3 ----
        sim = r.new_lg_sim()
        m_boot1 = sim.mark()
        r.bring_up_linkguard()
        m_fc1 = r.start_fc_linkguard("1")
        sim.wait_ev("flightctl", "START", 30.0, m_fc1)
        sim.wait_esc_guest(60.0, m_fc1)
        time.sleep(3.0)

        boot1_recs = sim.records()[m_boot1:]
        fc_lp = kh.first(kh.evs(boot1_recs, "flightctl", "LEAST_PRIV"))
        kicker_lp = kh.first(kh.evs(boot1_recs, "kicker", "LEAST_PRIV"))

        # ---- Scenario 1: Calm-hover PCI driver crash (slay -s SEGV devp-ivshmem) ----
        devp_pids_1 = r.pid_of("devp-ivshmem")
        devp_pid_1_before = devp_pids_1[-1] if devp_pids_1 else None
        fc_pid_1_before = r.current_fc_pid()
        hdr_1_before = bb.read_host_ktrace_hdr(args.shm)
        if hdr_1_before is not None:
            hdr_1_before = {k: v for k, v in hdr_1_before.items() if k != "pids"}
        stats_1_before = sim.stats() or {}
        m_s1 = sim.mark()
        r.sh(f"{kh.SLAY} -s SEGV devp-ivshmem")
        resumed_1 = sim.wait_ev("flightctl", "DATA_RESUMED", 10.0, m_s1)
        devp_pid_1_after = r.wait_new_pid("devp-ivshmem", devp_pid_1_before, timeout_s=5.0)
        time.sleep(2.0)
        fc_pids_1_after = r.pid_of("flightctl")
        fc_pid_1_after = fc_pids_1_after[-1] if fc_pids_1_after else None
        stats_1_after = sim.stats() or {}
        win_1 = sim.records()[m_s1:]
        false_aut_1 = kh.evs(win_1, "devp-ivshmem", "WATCHDOG_AUTOPSY")
        qmp_wd_1 = kh.evs(win_1, "qmp", "WATCHDOG")
        hdr_1_after = bb.read_host_ktrace_hdr(args.shm)
        if hdr_1_after is not None:
            hdr_1_after = {k: v for k, v in hdr_1_after.items() if k != "pids"}
        s1_checks = check_scenario_1_calm_crash(
            fc_lp,
            kicker_lp,
            devp_pid_1_before,
            devp_pid_1_after,
            fc_pid_1_before,
            fc_pid_1_after,
            resumed_1,
            stats_1_before,
            stats_1_after,
            false_aut_1,
            qmp_wd_1,
            hdr_1_before,
            hdr_1_after,
        )
        scenarios["1"] = {
            "title": SCENARIO_TITLES["1"],
            "result": "pass" if all(s1_checks.values()) else "fail",
            "checks": s1_checks,
            "flightctl_least_priv": fc_lp,
            "kicker_least_priv": kicker_lp,
            "devp_pid_before": devp_pid_1_before,
            "devp_pid_after": devp_pid_1_after,
            "flightctl_pid_before": fc_pid_1_before,
            "flightctl_pid_after": fc_pid_1_after,
            "data_resumed": resumed_1,
            "esc_safe_entries": stats_1_after.get("safe_entries"),
            "esc_max_stale_ms": stats_1_after.get("max_stale_ms"),
            "same_boot_restarts_before": (hdr_1_before or {}).get("same_boot_restarts"),
            "same_boot_restarts_after": (hdr_1_after or {}).get("same_boot_restarts"),
            "false_watchdog_autopsies": len(false_aut_1),
        }

        # ---- Scenario 2: Crosswind PCI driver crash (slay -s KILL devp-ivshmem under 2.0 N push) ----
        r.wait_guest_mode(15.0)
        time.sleep(1.5)
        devp_pids_2 = r.pid_of("devp-ivshmem")
        devp_pid_2_before = devp_pids_2[-1] if devp_pids_2 else None
        fc_pid_2_before = r.current_fc_pid()
        stats_2_before = sim.stats() or {}
        m_s2 = sim.mark()
        sim.wind_trigger_path.write_text(
            json.dumps({"fx": 2.0, "fy": 0.0, "fz": 0.0, "duration_s": 3.0}),
            encoding="utf-8",
        )
        wind_ev_2 = sim.wait_ev("sim-bridge", "WIND_PUSH", 5.0, m_s2)
        time.sleep(0.35)
        r.sh(f"{kh.SLAY} -s KILL devp-ivshmem")
        resumed_2 = sim.wait_ev("flightctl", "DATA_RESUMED", 10.0, m_s2)
        devp_pid_2_after = r.wait_new_pid("devp-ivshmem", devp_pid_2_before, timeout_s=5.0)
        time.sleep(5.5)  # allow 3.0 s wind push to complete and quadrotor to re-stabilize near (0,0,1)
        fc_pids_2_after = r.pid_of("flightctl")
        fc_pid_2_after = fc_pids_2_after[-1] if fc_pids_2_after else None
        stats_2_after = sim.stats() or {}
        win_2 = sim.records()[m_s2:]
        esc_safe_2 = [m for m in kh.esc_modes(win_2) if m.get("to") == "SAFE"]
        qmp_wd_2 = kh.evs(win_2, "qmp", "WATCHDOG")
        traj_rows = load_traj_rows(sim.traj_path)
        sim_t_start_2 = int((wind_ev_2 or {}).get("sim_time_ns") or 0) + 350_000_000
        sim_t_end_2 = int(stats_2_after.get("sim_time_ns") or 0)
        traj_2 = compute_traj_window_metrics(traj_rows, sim_t_start_2, sim_t_end_2)
        s2_checks = check_scenario_2_crosswind_crash(
            wind_ev_2,
            devp_pid_2_before,
            devp_pid_2_after,
            fc_pid_2_before,
            fc_pid_2_after,
            resumed_2,
            stats_2_before,
            stats_2_after,
            esc_safe_2,
            qmp_wd_2,
            traj_2,
        )
        scenarios["2"] = {
            "title": SCENARIO_TITLES["2"],
            "result": "pass" if all(s2_checks.values()) else "fail",
            "checks": s2_checks,
            "wind_push": wind_ev_2,
            "devp_pid_before": devp_pid_2_before,
            "devp_pid_after": devp_pid_2_after,
            "flightctl_pid_before": fc_pid_2_before,
            "flightctl_pid_after": fc_pid_2_after,
            "data_resumed": resumed_2,
            "esc_safe_entries": stats_2_after.get("safe_entries"),
            "esc_max_stale_ms": stats_2_after.get("max_stale_ms"),
            "trajectory_post_crash": traj_2,
        }

        # ---- Scenario 3: Post-driver-crash Tier-2 kicker -L hot-heal ----
        r.wait_guest_mode(15.0)
        time.sleep(1.5)
        kicker_pids_3_before = r.pid_of("kicker")
        kicker_pid_3_before = kicker_pids_3_before[-1] if kicker_pids_3_before else None
        fc_pid_3_before = r.current_fc_pid()
        stats_3_before = sim.stats() or {}
        m_s3 = sim.mark()
        inj_res_3, _att3, _txt3 = r.inject("hang", 301)
        rec_3 = sim.wait_ev("kicker", "RECOVERED", 12.0, m_s3)
        if rec_3:
            idx_rec = kh.pos(sim.records(), rec_3)
            sim.wait(
                lambda x: x.get("event") == "STATS" and x.get("mode") == "GUEST",
                10.0,
                (idx_rec if idx_rec is not None else m_s3) + 1,
            )
        time.sleep(1.0)
        kicker_pids_3_after = r.pid_of("kicker")
        kicker_pid_3_after = kicker_pids_3_after[-1] if kicker_pids_3_after else None
        stats_3_after = sim.stats() or {}
        win_3 = sim.records()[m_s3:]
        hang_3 = kh.first(kh.evs(win_3, "kicker", "HANG"))
        safe_set_3 = kh.first(kh.evs(win_3, "kicker", "SAFE_REQ_SET"))
        kill_3 = kh.first(kh.evs(win_3, "kicker", "CTL_KILL_REQ"))
        fc_start_3 = kh.first(
            [e for e in kh.evs(win_3, "flightctl", "START") if e.get("pid") != fc_pid_3_before]
        )
        safe_clr_3 = kh.first(kh.evs(win_3, "kicker", "SAFE_REQ_CLEARED"))
        modes_3 = kh.esc_modes(win_3)
        safe_mode_3 = kh.first([m for m in modes_3 if m.get("to") == "SAFE"])
        handback_3 = kh.first([m for m in kh.after(modes_3, safe_mode_3) if m.get("to") == "GUEST"])
        qmp_wd_3 = kh.evs(win_3, "qmp", "WATCHDOG")
        s3_checks = check_scenario_3_kicker_hot_heal(
            kicker_pid_3_before,
            kicker_pid_3_after,
            hang_3,
            safe_set_3,
            kill_3,
            fc_start_3,
            fc_pid_3_before,
            rec_3,
            safe_clr_3,
            handback_3,
            stats_3_before,
            stats_3_after,
            qmp_wd_3,
        )
        scenarios["3"] = {
            "title": SCENARIO_TITLES["3"],
            "result": "pass" if all(s3_checks.values()) else "fail",
            "checks": s3_checks,
            "injection": inj_res_3,
            "kicker_pid_before": kicker_pid_3_before,
            "kicker_pid_after": kicker_pid_3_after,
            "kicker_hang": hang_3,
            "kicker_safe_req_set": safe_set_3,
            "kicker_ctl_kill_req": kill_3,
            "flightctl_respawn_start": fc_start_3,
            "kicker_recovered": rec_3,
            "kicker_safe_req_cleared": safe_clr_3,
            "esc_handback": handback_3,
            "esc_handbacks_before": stats_3_before.get("handbacks"),
            "esc_handbacks_after": stats_3_after.get("handbacks"),
        }

        # ---- Transition cleanly to Boot 2 (unarmed watchdog) for Scenarios 4 & 5 ----
        m_reboot = sim.mark()
        c_reboot = console.size()
        r.sh(f"{kh.SLAY} -s TERM kicker")
        wd_boot2 = sim.wait_ev("qmp", "WATCHDOG", 10.0, m_reboot)
        rst_boot2 = sim.wait_ev("qmp", "RESET", 10.0, m_reboot)
        r.bites.append(
            {
                "scenario": "boot1_to_boot2_teardown",
                "t_watchdog_host_ns": (wd_boot2 or {}).get("t_mono_ns"),
                "t_reset_host_ns": (rst_boot2 or {}).get("t_mono_ns"),
            }
        )
        if not (rst_boot2 and r.wait_boot(c_reboot)):
            raise RuntimeError("boot 2 did not complete after Boot 1 teardown")

        # Close sim_bridge cleanly before Scenarios 4 & 5 (Scenario 5 runs shm_pingpong.py on args.shm).
        sim_out = kh.finish_sim(r)
        sim_closed = True
        time.sleep(0.5)

        # ---- BOOT 2: Scenario 4 (Orderly SIGTERM detach negative control) ----
        r.sh("./ham &")
        time.sleep(1.0)
        c_s4 = console.size()
        r.sh(f"./devp-ivshmem -H -v -g {kh.SHARED_GID} &")
        console.wait_for(r'"src":"devp-ivshmem","event":"start"[^\n]*\}', c_s4, 15.0)
        time.sleep(0.4)
        pids_s4_before = r.pid_of("devp-ivshmem")
        pid_s4_before = pids_s4_before[-1] if pids_s4_before else None
        dev_s4_before = r.dev_tether_exists()
        r.sh(f"{kh.SLAY} -s TERM devp-ivshmem")
        time.sleep(0.6)  # > 500 ms after SIGTERM
        pids_s4_after = r.pid_of("devp-ivshmem")
        dev_s4_after = r.dev_tether_exists()
        s4_checks = check_scenario_4_sigterm_detach(
            pid_s4_before, dev_s4_before, pids_s4_after, dev_s4_after
        )
        scenarios["4"] = {
            "title": SCENARIO_TITLES["4"],
            "result": "pass" if all(s4_checks.values()) else "fail",
            "checks": s4_checks,
            "pid_before_sigterm": pid_s4_before,
            "dev_tether0_before": dev_s4_before,
            "pids_after_600ms": pids_s4_after,
            "dev_tether0_after": dev_s4_after,
        }

        # ---- BOOT 2: Scenario 5 (Sub-Tick -S 500 Hz A/B: -H vs -H -S, 12 s each) ----
        std_ab = r.measure_subtick_echo(subtick=False, pub_s=12, echo_s=16)
        sub_ab = r.measure_subtick_echo(subtick=True, pub_s=12, echo_s=16)
        s5_checks = check_scenario_5_subtick_ab(std_ab, sub_ab)
        std_ticks = int(std_ab.get("driver_ticks") or 0)
        sub_ticks = int(sub_ab.get("driver_ticks") or 0)
        tick_ratio = round(sub_ticks / std_ticks, 3) if std_ticks > 0 else None
        scenarios["5"] = {
            "title": SCENARIO_TITLES["5"],
            "result": "pass" if all(s5_checks.values()) else "fail",
            "checks": s5_checks,
            "standard_1ms_tick_wheel": std_ab,
            "subtick_500us": sub_ab,
            "tick_ratio_subtick_over_std": tick_ratio,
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
        (raw_dir / "linkguard-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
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
        "suite": "TETHER LinkGuard 5-scenario QEMU verification & benchmark",
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "mujoco_version": mujoco.__version__,
        "guest_uname": r.guest.get("uname", ""),
        "code": code,
        "pass_rules": "docs/decisions.md LINKGUARD-01 (fixed before the run)",
        "timing_note": (
            "QEMU/KVM nested in WSL2; comparisons only; single clock per number (CLOCK-01): "
            "'host' = host monotonic/perf_counter, 'guest' = QNX CLOCK_MONOTONIC"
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
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR), help="raw logs directory")
    parser.add_argument("--shm", default="/dev/shm/tether-linkguard", help="ivshmem backing file")
    parser.add_argument("--qmp", default="/tmp/tether-linkguard-qmp.sock", help="QMP unix socket")
    parser.add_argument("--boot-timeout", type=float, default=90.0)
    parser.add_argument("--sdp-version", default="8.0.6")
    parser.add_argument("--label", default="QEMU/KVM nested in WSL2")
    args = parser.parse_args(argv)

    res = execute(args)
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(f"linkguard-qemu: {res['passed']} -> {out_path}", flush=True)
    for sid in SCENARIO_ORDER:
        print(f"  [{sid}] {res['summary'][sid]}: {SCENARIO_TITLES[sid]}", flush=True)
    return 0 if res["passed"] == f"{len(SCENARIO_ORDER)} of {len(SCENARIO_ORDER)}" else 1


if __name__ == "__main__":
    sys.exit(main())
