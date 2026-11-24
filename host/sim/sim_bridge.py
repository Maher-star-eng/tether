#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host-side 1 kHz MuJoCo <-> shared-memory bridge, ESC gate, QMP watcher, and fake watchdog.

Ties the MuJoCo quadrotor plant, seqlocked shared-memory ABI, ESC safe-state machine,
SafeDescent controller, optional QMP listener, and optional host-emulated watchdog
into a single 1 kHz loop.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from contextlib import nullcontext
import json
import mmap
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any, TextIO

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
_QMP_DIR = _HERE.parents[0] / "qmp"
for _p in (str(_HERE), str(_BRIDGE_DIR), str(_QMP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mujoco  # noqa: E402

import abi  # noqa: E402
import esc as esc_mod  # noqa: E402
import hover_c  # noqa: E402
import plant as plant_mod  # noqa: E402
import qmp_watch  # noqa: E402
import run_hover  # noqa: E402
import safe_descent  # noqa: E402

clock_ns = time.perf_counter_ns

VIEW_SYNC_STRIDE: int = 16
HOST_LAG_REANCHOR_NS: int = 50_000_000  # 50 ms
SLEEP_GUARD_NS: int = 1_500_000         # spin final ~1.5 ms for 1 kHz accuracy


def default_shm_path() -> Path:
    if os.name == "nt":
        return Path(tempfile.gettempdir()) / "tether_shm.bin"
    return Path("/dev/shm/tether")


def percentile(sorted_vals: list[int], p: float) -> int | None:
    if not sorted_vals:
        return None
    k = min(
        len(sorted_vals) - 1,
        max(0, int(round(p / 100.0 * len(sorted_vals) + 0.5)) - 1),
    )
    return sorted_vals[k]


def open_shm_file(path: str | Path, min_size: int = abi.SHM_SIZE) -> tuple[Any, mmap.mmap]:
    """Open (creating and sizing if missing/too small) and mmap a shared-memory file."""
    shm_path = Path(path)
    shm_path.parent.mkdir(parents=True, exist_ok=True)
    if not shm_path.exists() or shm_path.stat().st_size < min_size:
        with open(shm_path, "a+b") as init_f:
            init_f.truncate(min_size)
    f = open(shm_path, "r+b")
    mm = mmap.mmap(f.fileno(), os.path.getsize(shm_path))
    return f, mm


class SimBridge:
    """1 kHz host simulation bridge with ESC safety gating and safe-descent takeover."""

    def __init__(
        self,
        plant: plant_mod.QuadPlant,
        bridge: abi.Bridge,
        esc: esc_mod.EscModel | None = None,
        safe: safe_descent.SafeDescent | None = None,
        *,
        qmp: qmp_watch.QmpClient | None = None,
        fake_wdt_ms: float = 0.0,
        log_file: TextIO | None = None,
        print_modes: bool = False,
        lib_path: str | Path | None = None,
    ) -> None:
        if fake_wdt_ms < 0.0:
            raise ValueError(f"fake_wdt_ms must be >= 0, got {fake_wdt_ms}")

        self.plant = plant
        self.bridge = bridge
        self.qmp = qmp
        self.fake_wdt_ms = float(fake_wdt_ms)
        self._log_file = log_file
        self._print_modes = print_modes
        self._had_qmp = qmp is not None

        # Only initialize header if magic or version do not match; preserve counters otherwise.
        hdr = self.bridge.header()
        if hdr["magic"] != abi.MAGIC or hdr["version"] != abi.ABI_VERSION:
            self.bridge.init_header()
            hdr = self.bridge.header()

        self.events: list[dict[str, Any]] = []
        self.steps: int = 0
        self.host_overruns: int = 0
        self.cmd_ages: list[int] = []
        self.last_motors: tuple[float, float, float, float] = esc_mod.ZERO_MOTORS
        self.touchdowns: list[dict[str, Any]] = []

        if esc is None:
            self.esc = esc_mod.EscModel(
                initial_guest_seq=hdr["guest_seq"],
                event_sink=self._record_event,
            )
        else:
            self.esc = esc
            prev_sink = esc._event_sink

            def _chained(rec: dict[str, Any]) -> None:
                if prev_sink is not None:
                    prev_sink(rec)
                self._record_event(rec)

            esc._event_sink = _chained

        self._owned_tmp: tempfile.TemporaryDirectory[str] | None = None
        if safe is None:
            if lib_path is None:
                self._owned_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
                resolved_lib: str | Path = hover_c.build_lib(Path(self._owned_tmp.name))
            else:
                resolved_lib = lib_path
            self.safe = safe_descent.SafeDescent(resolved_lib, self.plant.params())
            self.lib_path: Path | None = Path(resolved_lib)
        else:
            self.safe = safe
            self.lib_path = None if lib_path is None else Path(lib_path)

    def close(self) -> None:
        if self._owned_tmp is not None:
            self._owned_tmp.cleanup()
            self._owned_tmp = None

    def _record_event(self, rec: dict[str, Any]) -> None:
        self.events.append(rec)
        if self._log_file is not None:
            line = json.dumps(rec, separators=(",", ":"))
            print(line, file=self._log_file, flush=True)
        if self._print_modes and rec.get("src") == "esc" and rec.get("event") == "MODE":
            t_sim_s = rec.get("sim_time_ns", 0) / 1e9
            print(
                f"[sim_bridge t={t_sim_s:.3f}s] ESC {rec.get('from')} -> {rec.get('to')} "
                f"(reason={rec.get('reason')}, tier={rec.get('tier')})",
                file=sys.stderr,
                flush=True,
            )

    def _drain_qmp(self, sim_ns: int) -> None:
        if self.qmp is None:
            return
        while True:
            try:
                msg = self.qmp.read_message(timeout=0.0)
            except (ConnectionError, OSError) as exc:
                self._record_event(
                    {
                        "t_mono_ns": clock_ns(),
                        "sim_time_ns": sim_ns,
                        "src": "qmp",
                        "event": "DISCONNECTED",
                        "fault_id": None,
                        "tier": None,
                        "detail": str(exc),
                    }
                )
                try:
                    self.qmp.close()
                except OSError:
                    pass
                self.qmp = None
                break
            if msg is None:
                break
            if "event" in msg:
                rec = qmp_watch.to_record(msg, clock_ns())
                rec["sim_time_ns"] = sim_ns
                self._record_event(rec)
                if msg.get("event") == "WATCHDOG":
                    self.esc.trigger_safe(
                        source="qmp_watchdog",
                        fault_id=rec.get("fault_id"),
                        tier=3,
                        sim_time_ns=sim_ns,
                    )

    def step(self) -> tuple[float, float, float, float]:
        """Execute one 1 ms host safety + physics + bridge cycle."""
        sim_ns = self.plant.time_ns()

        # 1. Read hdr.flags and read_cmd().
        hdr = self.bridge.header()
        safe_req = bool(hdr["flags"] & abi.FLAG_SAFE_STATE_REQ)
        current_frame = int(hdr["host_seq"] // 2)
        got_cmd = self.bridge.read_cmd()
        if got_cmd is not None:
            cmd, guest_seq = got_cmd
            cmd_motors: Sequence[float] | None = cmd.motor
        else:
            cmd = None
            guest_seq = None
            cmd_motors = None

        # 2. Feed the ESC and record command age on fresh valid commands.
        prev_fresh = self.esc.fresh_cmds
        self.esc.step(
            sim_time_ns=sim_ns,
            motors=cmd_motors,
            guest_seq=guest_seq,
            safe_state_req=safe_req,
        )
        if self.esc.fresh_cmds > prev_fresh and cmd is not None:
            self.cmd_ages.append(current_frame - int(cmd.heartbeat))

        # 3. Drain QMP events (non-blocking) and trigger SAFE on WATCHDOG.
        self._drain_qmp(sim_ns)

        # 4. Host-emulated watchdog (when --fake-wdt-ms > 0; emulation only, no QEMU).
        if self.fake_wdt_ms > 0.0 and self.esc.mode == esc_mod.EscMode.GUEST:
            limit_ns = int(round(self.fake_wdt_ms * 1_000_000.0))
            if self.esc.stale_ns >= limit_ns:
                self._record_event(
                    {
                        "t_mono_ns": clock_ns(),
                        "sim_time_ns": sim_ns,
                        "src": "fake-wdt",
                        "event": "WATCHDOG",
                        "fault_id": None,
                        "tier": 3,
                        "timeout_ms": self.fake_wdt_ms,
                        "label": "host emulation of i6300esb (no QEMU)",
                    }
                )
                self.esc.trigger_safe(
                    source="fake-wdt",
                    fault_id=None,
                    tier=3,
                    sim_time_ns=sim_ns,
                )

        # 5. Choose motors by ESC mode; step plant; update SafeDescent touchdown/landed.
        dt = self.plant.dt
        if self.esc.mode == esc_mod.EscMode.SAFE:
            if not self.safe.engaged:
                self.safe.engage(self.plant)
            motors = self.safe.compute_motors(self.plant.state(), dt)
        else:
            if self.safe.engaged:
                self.safe.disengage()
            motors = self.esc.motors

        self.last_motors = motors
        self.plant.set_motors(motors)
        self.plant.step(1)
        self.steps += 1

        if self.esc.mode == esc_mod.EscMode.SAFE:
            first_touch, landed = self.safe.observe_post_step(self.plant, dt)
            if first_touch and self.safe.touchdown is not None:
                td = self.safe.touchdown
                self.touchdowns.append(td)
                self._record_event(
                    {
                        "t_mono_ns": clock_ns(),
                        "sim_time_ns": self.plant.time_ns(),
                        "src": "safe-descent",
                        "event": "TOUCHDOWN",
                        "fault_id": None,
                        "tier": None,
                        **td,
                    }
                )
            if landed:
                self.esc.notify_landed(sim_time_ns=self.plant.time_ns())
                self.last_motors = self.esc.motors

        # 6. Publish latest plant state into shared memory.
        self.bridge.write_state(self.plant.state())
        return self.last_motors

    def _pace_step(self, deadline_ns: int) -> int:
        """Hybrid sleep+spin until deadline_ns; return updated deadline_ns."""
        now_ns = clock_ns()
        if now_ns > deadline_ns:
            lag_ns = now_ns - deadline_ns
            self.host_overruns += 1
            if lag_ns > HOST_LAG_REANCHOR_NS:
                self._record_event(
                    {
                        "t_mono_ns": now_ns,
                        "sim_time_ns": self.plant.time_ns(),
                        "src": "sim-bridge",
                        "event": "HOST_LAG",
                        "fault_id": None,
                        "tier": None,
                        "lag_ms": round(lag_ns / 1_000_000.0, 3),
                    }
                )
                return now_ns
            return deadline_ns

        rem_ns = deadline_ns - now_ns
        if rem_ns > SLEEP_GUARD_NS + 500_000:
            time.sleep((rem_ns - SLEEP_GUARD_NS) / 1_000_000_000.0)
        while clock_ns() < deadline_ns:
            pass
        return deadline_ns

    def run(
        self,
        seconds: float,
        *,
        pace: str = "none",
        guest: Callable[[abi.Bridge], None] | None = None,
        viewer: Any = None,
    ) -> dict[str, Any]:
        """Run for `seconds` of simulation time and return final metrics."""
        if seconds <= 0.0:
            raise ValueError(f"seconds must be > 0, got {seconds}")
        if pace not in ("realtime", "none"):
            raise ValueError(f"pace must be 'realtime' or 'none', got {pace!r}")

        if self.bridge.header()["host_seq"] == 0:
            self.bridge.write_state(self.plant.state())

        dt = self.plant.dt
        period_ns = int(round(dt * 1_000_000_000.0))
        total_steps = max(1, int(round(seconds / dt)))
        deadline_ns = clock_ns()

        for step_idx in range(total_steps):
            if viewer is not None and not viewer.is_running():
                break
            if guest is not None:
                guest(self.bridge)
            self.step()
            if viewer is not None and (
                step_idx % VIEW_SYNC_STRIDE == 0 or step_idx + 1 == total_steps
            ):
                _update_viewer_overlay(viewer, self)
                viewer.sync()
            if pace == "realtime":
                deadline_ns = self._pace_step(deadline_ns + period_ns)

        return self.metrics()

    def metrics(self) -> dict[str, Any]:
        """Build final summary metrics dictionary."""
        esc_st = self.esc.stats()
        sorted_ages = sorted(self.cmd_ages)
        st_final = self.plant.state()
        if self.fake_wdt_ms > 0.0:
            label = "MuJoCo sim on host (fake-wdt host emulation; no QEMU)"
        elif self._had_qmp:
            label = "MuJoCo sim on host + QMP"
        else:
            label = "MuJoCo sim on host"

        return {
            "tool": "sim_bridge.py",
            "label": label,
            "mujoco_version": mujoco.__version__,
            "python_version": platform.python_version(),
            "fake_wdt_emulation": self.fake_wdt_ms > 0.0,
            "fake_wdt_ms": self.fake_wdt_ms,
            "seconds": round(self.steps * self.plant.dt, 6),
            "steps": self.steps,
            "esc_mode": esc_st["mode"],
            "fresh_cmds": esc_st["fresh_cmds"],
            "missed_frames": esc_st["missed_frames"],
            "max_stale_ms": esc_st["max_stale_ms"],
            "unsafe_cmds": esc_st["unsafe_cmds"],
            "safe_entries": esc_st["safe_entries"],
            "rearms": esc_st["rearms"],
            "cmd_age_frames": {
                "p50": percentile(sorted_ages, 50),
                "p99": percentile(sorted_ages, 99),
                "max": sorted_ages[-1] if sorted_ages else None,
            },
            "host_overruns": self.host_overruns,
            "mode_changes": list(self.esc.mode_changes),
            "touchdown": self.safe.touchdown,
            "touchdowns": list(self.touchdowns),
            "final_pos": [
                round(st_final.pos[0], 6),
                round(st_final.pos[1], 6),
                round(st_final.pos[2], 6),
            ],
            "final_tilt_deg": round(self.plant.tilt_deg(), 4),
        }


def _update_viewer_overlay(viewer: Any, sb: SimBridge) -> None:
    """Display ESC mode, safe-descent phase, and sim time on the passive viewer.

    Uses Handle.set_texts([(font, gridpos, text1, text2)]), documented in the
    MuJoCo 4.0.1 Python Bindings ("Passive Viewer", doc/python.rst,
    https://mujoco.readthedocs.io/en/stable/python.html#passive-viewer).
    """
    if viewer is None or not hasattr(viewer, "set_texts"):
        return
    sim_t = float(sb.plant.data.time)
    safe_phase = sb.safe.phase if sb.esc.mode == esc_mod.EscMode.SAFE else "-"
    viewer.set_texts(
        [
            (
                int(mujoco.mjtFontScale.mjFONTSCALE_150),
                int(mujoco.mjtGridPos.mjGRID_TOPLEFT),
                f"ESC: {sb.esc.mode}\nSafe phase: {safe_phase}\nSim time: {sim_t:.2f} s",
                "",
            )
        ]
    )


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the 1 kHz host MuJoCo <-> shared-memory safety bridge."
    )
    parser.add_argument(
        "--shm",
        default=str(default_shm_path()),
        help="shared-memory backing file path",
    )
    parser.add_argument("--seconds", type=float, default=10.0, help="run duration in s")
    parser.add_argument(
        "--pace",
        choices=("realtime", "none"),
        default="realtime",
        help="loop pacing mode (default: realtime)",
    )
    parser.add_argument("--qmp", metavar="ADDR", help="QMP socket address (unix:... or tcp:...)")
    parser.add_argument(
        "--fake-wdt-ms",
        type=float,
        default=0.0,
        metavar="N",
        help="host-emulated watchdog timeout in ms when no QEMU is attached (0 = off)",
    )
    parser.add_argument(
        "--fake-guest",
        action="store_true",
        help="spawn host/sim/fake_flightctl.py on the same shared-memory file",
    )
    parser.add_argument(
        "--guest-args",
        default="",
        help="extra CLI arguments forwarded to fake_flightctl.py",
    )
    parser.add_argument(
        "--guest-delay",
        type=float,
        default=None,
        metavar="S",
        help="seconds to step DISARMED on the ground before spawning --fake-guest "
        "(default: 2.0 with --view, 0.0 otherwise)",
    )
    parser.add_argument(
        "--view",
        action="store_true",
        help="open MuJoCo passive viewer",
    )
    parser.add_argument(
        "--exit-when-done",
        action="store_true",
        help="with --view, close the viewer automatically when --seconds elapses",
    )
    parser.add_argument("--log", metavar="PATH", help="write JSONL events to PATH")
    parser.add_argument("--json", metavar="PATH", help="write final JSON metrics to PATH")
    args = parser.parse_args(argv)

    shm_file: Any = None
    mm: mmap.mmap | None = None
    br: abi.Bridge | None = None
    qmp_client: qmp_watch.QmpClient | None = None
    log_fp: TextIO | None = None
    guest_proc: subprocess.Popen[Any] | None = None
    sb: SimBridge | None = None

    try:
        shm_file, mm = open_shm_file(args.shm, abi.SHM_SIZE)
        br = abi.Bridge(mm)

        if args.log:
            log_path = Path(args.log)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fp = open(log_path, "w", encoding="utf-8")

        if args.qmp:
            qmp_client = qmp_watch.QmpClient(qmp_watch.connect(args.qmp, timeout=5.0))
            qmp_client.handshake(timeout=5.0)

        plant = plant_mod.QuadPlant()
        sb = SimBridge(
            plant=plant,
            bridge=br,
            qmp=qmp_client,
            fake_wdt_ms=float(args.fake_wdt_ms),
            log_file=log_fp,
            print_modes=True,
        )

        # Publish initial state before any guest starts so frame 1 is immediately ready.
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        guest_delay_s = (
            (2.0 if args.view else 0.0)
            if args.guest_delay is None
            else float(args.guest_delay)
        )
        if guest_delay_s < 0.0:
            raise ValueError(f"--guest-delay must be >= 0, got {guest_delay_s}")

        if args.view:
            from mujoco import viewer as mj_viewer

            viewer_cm: Any = mj_viewer.launch_passive(plant.model, plant.data)
        else:
            viewer_cm = nullcontext(None)

        with viewer_cm as viewer:
            if viewer is not None:
                _update_viewer_overlay(viewer, sb)
                viewer.sync()
                run_hover._focus_viewer_window(timeout_s=3.0)

            if guest_delay_s > 0.0 and (viewer is None or viewer.is_running()):
                sb.run(
                    seconds=guest_delay_s,
                    pace="realtime",
                    viewer=viewer,
                )

            if args.fake_guest and (viewer is None or viewer.is_running()):
                guest_seconds = (
                    max(float(args.seconds) + 2.0, 3600.0)
                    if (args.view and not args.exit_when_done)
                    else float(args.seconds) + 2.0
                )
                guest_cmd = [
                    sys.executable,
                    str(_HERE / "fake_flightctl.py"),
                    "--shm",
                    str(args.shm),
                    "--seconds",
                    str(guest_seconds),
                    "--params-json",
                    json.dumps(plant.params()),
                ]
                if sb.lib_path is not None:
                    guest_cmd.extend(["--lib", str(sb.lib_path)])
                if args.guest_args.strip():
                    guest_cmd.extend(shlex.split(args.guest_args, posix=(os.name != "nt")))
                guest_proc = subprocess.Popen(guest_cmd)

            if viewer is None or viewer.is_running():
                summary = sb.run(
                    seconds=float(args.seconds),
                    pace=str(args.pace),
                    viewer=viewer,
                )
            else:
                summary = sb.metrics()

            line = json.dumps(summary)
            print(line, flush=True)
            if args.json:
                out_path = Path(args.json)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(line + "\n", encoding="utf-8")

            if viewer is not None and not args.exit_when_done and viewer.is_running():
                print(
                    "[sim_bridge] Run complete; keeping bridge live until viewer is closed "
                    "(pass --exit-when-done to exit automatically).",
                    file=sys.stderr,
                    flush=True,
                )
                period_ns = int(round(plant.dt * 1_000_000_000.0))
                deadline_ns = clock_ns()
                hold_idx = 0
                while viewer.is_running():
                    sb.step()
                    hold_idx += 1
                    if hold_idx % VIEW_SYNC_STRIDE == 0:
                        _update_viewer_overlay(viewer, sb)
                        viewer.sync()
                    if args.pace == "realtime":
                        deadline_ns = sb._pace_step(deadline_ns + period_ns)

        return 0
    finally:
        _terminate_proc(guest_proc)
        if sb is not None:
            sb.close()
        if qmp_client is not None:
            try:
                qmp_client.close()
            except OSError:
                pass
        if log_fp is not None:
            log_fp.close()
        if br is not None:
            br.release()
        if mm is not None:
            mm.close()
        if shm_file is not None:
            shm_file.close()


if __name__ == "__main__":
    sys.exit(main())
