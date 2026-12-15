#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host-side 1 kHz MuJoCo <-> shared-memory bridge, ESC gate, QMP watcher, and fake watchdog.

Ties the MuJoCo quadrotor plant, seqlocked shared-memory ABI, ESC safe-state machine,
SafeDescent controller, optional QMP listener, and optional host-emulated watchdog
into a single 1 kHz loop.
"""
from __future__ import annotations

import argparse
from array import array
import bisect
from collections.abc import Callable, Sequence
from contextlib import nullcontext
import json
import math
import mmap
import os
from pathlib import Path
import platform
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, TextIO
import webbrowser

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
import ktrace as ktrace_mod  # noqa: E402
import plant as plant_mod  # noqa: E402
import qmp_watch  # noqa: E402
import run_hover  # noqa: E402
import safe_descent  # noqa: E402

clock_ns = time.perf_counter_ns

VIEW_SYNC_STRIDE: int = 16
HOST_LAG_REANCHOR_NS: int = 50_000_000  # 50 ms
SLEEP_GUARD_NS: int = 1_500_000         # spin final ~1.5 ms for 1 kHz accuracy
# Provisional ESC command-staleness timeout (docs/decisions.md HANG-01, THRESH-02: < 0.5 s).
DEFAULT_ESC_STALE_MS: float = 300.0
MAX_ESC_STALE_MS: float = 500.0

AGE_HIST_BUCKETS: int = 256  # exact frame-age bins 0..255 + overflow bin 256
INTERARRIVAL_FINITE_EDGES_US: tuple[int, ...] = (
    0, 800, 900, 950, 1000, 1050, 1100, 1200, 1500, 2000, 5000
)
INTERARRIVAL_UPPER_EDGES_US: tuple[int, ...] = INTERARRIVAL_FINITE_EDGES_US[1:]
INTERARRIVAL_EDGES_JSON: list[int | str] = [*INTERARRIVAL_FINITE_EDGES_US, "inf"]

# Optional per-step trace (--step-trace): one row of int64 per 1 ms host step, kept in memory and written
# when the run ends, so the loop does no file I/O. Times: t_host_* are this process's perf_counter_ns (host
# clock), sim_ns is simulated time, guest_mono_ns is the QNX CLOCK_MONOTONIC stamp the guest put into its
# command (guest clock). -1 means "no command read on this step".
STEP_TRACE_COLUMNS: tuple[str, ...] = (
    "step", "sim_ns", "t_host_start_ns", "t_host_end_ns", "host_seq", "guest_seq", "heartbeat",
    "guest_mono_ns", "fresh", "missed", "stale_ns", "mode",
)
STEP_TRACE_MODES: dict[esc_mod.EscMode, int] = {
    esc_mod.EscMode.DISARMED: 0, esc_mod.EscMode.GUEST: 1, esc_mod.EscMode.SAFE: 2, esc_mod.EscMode.LANDED: 3,
}
STEP_TRACE_FORMAT: str = "tether-step-trace-1"


def validate_esc_stale_ms(esc_stale_ms: float) -> float:
    """Validate --esc-stale-ms / esc_stale_ms: 0 (off) or strictly in (0, 500) ms (HANG-01)."""
    if isinstance(esc_stale_ms, bool) or not isinstance(esc_stale_ms, (int, float)):
        raise ValueError(f"esc_stale_ms must be a number, got {esc_stale_ms!r}")
    val = float(esc_stale_ms)
    if not math.isfinite(val) or val < 0.0 or val >= MAX_ESC_STALE_MS:
        raise ValueError(
            f"esc_stale_ms must be 0 (off) or in (0, {MAX_ESC_STALE_MS:g}) ms "
            f"(docs/decisions.md HANG-01: under 0.5 s), got {esc_stale_ms!r}"
        )
    return val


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
        stats_ms: float = 100.0,
        log_file: TextIO | None = None,
        traj_file: TextIO | None = None,
        record_traj_ms: float = 4.0,
        print_modes: bool = False,
        lib_path: str | Path | None = None,
        publish_every: int = 1,
        esc_cmd_period_ns: int | None = None,
        esc_arm_gap_ns: int | None = None,
        esc_stale_ms: float = DEFAULT_ESC_STALE_MS,
        step_trace_path: str | Path | None = None,
        blackbox_kev_path: str | Path | None = None,
        wind_trigger_path: str | Path | None = None,
    ) -> None:
        if fake_wdt_ms < 0.0:
            raise ValueError(f"fake_wdt_ms must be >= 0, got {fake_wdt_ms}")
        if stats_ms < 0.0:
            raise ValueError(f"stats_ms must be >= 0, got {stats_ms}")
        if record_traj_ms < 0.0:
            raise ValueError(f"record_traj_ms must be >= 0, got {record_traj_ms}")
        if isinstance(publish_every, bool) or not isinstance(publish_every, int) or publish_every < 1:
            raise ValueError(f"publish_every must be an int >= 1, got {publish_every!r}")
        validated_esc_stale_ms = validate_esc_stale_ms(esc_stale_ms)

        self.plant = plant
        self.bridge = bridge
        self.publish_every: int = publish_every
        self.esc_stale_ms: float = validated_esc_stale_ms
        self.qmp = qmp
        self.fake_wdt_ms = float(fake_wdt_ms)
        self.stats_ms = float(stats_ms)
        self._stats_stride: int = (
            max(1, int(round((self.stats_ms / 1000.0) / self.plant.dt)))
            if self.stats_ms > 0.0
            else 0
        )
        self._log_file = log_file
        self._traj_file = traj_file
        self.record_traj_ms = float(record_traj_ms)
        self._traj_stride: int = (
            max(1, int(round((self.record_traj_ms / 1000.0) / self.plant.dt)))
            if (self._traj_file is not None and self.record_traj_ms > 0.0)
            else 0
        )
        self._traj_lines_written: int = 0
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
        self.evring_records: int = 0
        self.evring_resyncs: int = 0
        self.evring_bad_json: int = 0
        self.cmd_ages: list[int] = []
        self._age_hist: list[int] = [0] * (AGE_HIST_BUCKETS + 1)
        self._age_count: int = 0
        self._age_max: int | None = None
        self._interarrival_counts: list[int] = [0] * len(INTERARRIVAL_FINITE_EDGES_US)
        self._prev_guest_mono_ns: int | None = None
        self._last_fresh_sim_ns: int | None = None
        self.last_motors: tuple[float, float, float, float] = esc_mod.ZERO_MOTORS
        self.touchdowns: list[dict[str, Any]] = []
        self._safe_engaged_entry: int = 0
        self._step_trace_path: Path | None = None if step_trace_path is None else Path(step_trace_path)
        self._trace: array[int] | None = array("q") if step_trace_path is not None else None
        self._blackbox_kev_path: Path | None = (
            None if blackbox_kev_path is None else Path(blackbox_kev_path)
        )
        self._blackbox_captures: int = 0
        self._wind_trigger_path: Path | None = (
            None if wind_trigger_path is None else Path(wind_trigger_path)
        )
        if qmp is not None:
            ktrace_mod.warm_fastpath()

        if esc is None:
            esc_stale_ns: int | None = (
                None
                if self.esc_stale_ms == 0.0
                else max(1, int(round(self.esc_stale_ms * 1_000_000.0)))
            )
            esc_kwargs: dict[str, Any] = {
                "initial_guest_seq": hdr["guest_seq"],
                "event_sink": self._record_event,
                "stale_safe_ns": esc_stale_ns,
            }
            if esc_cmd_period_ns is not None:
                esc_kwargs["cmd_period_ns"] = esc_cmd_period_ns
            if esc_arm_gap_ns is not None:
                esc_kwargs["arm_gap_ns"] = esc_arm_gap_ns
            self.esc = esc_mod.EscModel(**esc_kwargs)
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

    def write_step_trace(self) -> None:
        """Write the per-step trace (a JSON header line, then raw int64 rows); no-op without --step-trace."""
        if self._trace is None or self._step_trace_path is None:
            return
        head = {
            "format": STEP_TRACE_FORMAT,
            "columns": list(STEP_TRACE_COLUMNS),
            "dtype": "int64",
            "byteorder": sys.byteorder,
            "rows": len(self._trace) // len(STEP_TRACE_COLUMNS),
            "publish_every": self.publish_every,
            "esc_stale_ms": self.esc.stats()["stale_safe_ms"],
            "step_ns": int(round(self.plant.dt * 1e9)),
            "modes": {str(m): code for m, code in STEP_TRACE_MODES.items()},
            "clocks": "t_host_*_ns: this process's time.perf_counter_ns (host); sim_ns: simulated time; "
                      "guest_mono_ns: QNX CLOCK_MONOTONIC stamp of the guest's command (guest clock)",
        }
        self._step_trace_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._step_trace_path, "wb") as f:
            f.write(json.dumps(head).encode("utf-8") + b"\n")
            self._trace.tofile(f)

    def close(self) -> None:
        self.write_step_trace()
        if self._traj_file is not None:
            try:
                self._traj_file.flush()
            except (OSError, ValueError):
                pass
        if self._owned_tmp is not None:
            self._owned_tmp.cleanup()
            self._owned_tmp = None

    def _current_label(self) -> str:
        if self.fake_wdt_ms > 0.0:
            return "MuJoCo sim on host (fake-wdt host emulation; no QEMU)"
        if self._had_qmp:
            return "MuJoCo sim on host + QMP"
        return "MuJoCo sim on host"

    def _record_age_and_interarrival(
        self,
        age_frames: int,
        guest_mono_ns: int,
        sim_ns: int,
    ) -> None:
        self.cmd_ages.append(age_frames)
        bucket = 0 if age_frames <= 0 else min(AGE_HIST_BUCKETS, age_frames)
        self._age_hist[bucket] += 1
        self._age_count += 1
        if self._age_max is None or age_frames > self._age_max:
            self._age_max = age_frames

        if self._prev_guest_mono_ns is not None:
            delta_us = max(0.0, (guest_mono_ns - self._prev_guest_mono_ns) / 1000.0)
            bin_idx = bisect.bisect_right(INTERARRIVAL_UPPER_EDGES_US, delta_us)
            self._interarrival_counts[bin_idx] += 1
        self._prev_guest_mono_ns = guest_mono_ns
        self._last_fresh_sim_ns = sim_ns

    def _age_summary_from_hist(self) -> dict[str, int | None]:
        if self._age_count == 0:
            return {"p50": None, "p99": None, "max": None}

        def _rank_pct(p: float) -> int:
            want = min(
                self._age_count,
                max(1, int(round(p / 100.0 * self._age_count + 0.5))),
            )
            seen = 0
            for idx, count in enumerate(self._age_hist):
                seen += count
                if seen >= want:
                    if idx == AGE_HIST_BUCKETS and self._age_max is not None:
                        return self._age_max
                    return idx
            return self._age_max if self._age_max is not None else 0

        return {
            "p50": _rank_pct(50.0),
            "p99": _rank_pct(99.0),
            "max": self._age_max,
        }

    def _emit_stats(self, sim_ns: int) -> None:
        esc_st = self.esc.stats()
        safe_phase = self.safe.phase if self.esc.mode == esc_mod.EscMode.SAFE else "IDLE"
        self._record_event(
            {
                "t_mono_ns": clock_ns(),
                "sim_time_ns": sim_ns,
                "src": "sim-bridge",
                "event": "STATS",
                "fault_id": None,
                "tier": None,
                "label": self._current_label(),
                "mode": esc_st["mode"],
                "fresh_cmds": esc_st["fresh_cmds"],
                "missed_frames": esc_st["missed_frames"],
                "max_stale_ms": esc_st["max_stale_ms"],
                "unsafe_cmds": esc_st["unsafe_cmds"],
                "safe_entries": esc_st["safe_entries"],
                "stale_safe_entries": esc_st["stale_safe_entries"],
                "handbacks": esc_st["handbacks"],
                "rearms": esc_st["rearms"],
                "esc_stale_ms": esc_st["stale_safe_ms"],
                "host_overruns": self.host_overruns,
                "publish_every": self.publish_every,
                "evring_records": self.evring_records,
                "evring_resyncs": self.evring_resyncs,
                "evring_bad_json": self.evring_bad_json,
                "cmd_age_frames": self._age_summary_from_hist(),
                "motors_applied": [
                    float(self.last_motors[0]),
                    float(self.last_motors[1]),
                    float(self.last_motors[2]),
                    float(self.last_motors[3]),
                ],
                "safe_phase": safe_phase,
                "last_fresh_sim_ns": self._last_fresh_sim_ns,
                "interarrival_hist": {
                    "edges": list(INTERARRIVAL_EDGES_JSON),
                    "counts": list(self._interarrival_counts),
                },
            }
        )

    def _record_event(self, rec: dict[str, Any]) -> None:
        if (
            rec.get("src") == "esc"
            and rec.get("event") == "MODE"
            and rec.get("to") == "SAFE"
            and "last_fresh_sim_ns" not in rec
        ):
            rec["last_fresh_sim_ns"] = self._last_fresh_sim_ns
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
                    self._capture_blackbox_on_watchdog(sim_ns, rec.get("fault_id"))

    def _poll_wind_trigger(self, sim_ns: int) -> None:
        """Poll optional JSON trigger file to inject a timed plant wind push without altering default loops."""
        if self._wind_trigger_path is None or not self._wind_trigger_path.is_file():
            return
        try:
            raw = self._wind_trigger_path.read_text(encoding="utf-8")
            self._wind_trigger_path.unlink(missing_ok=True)
            cfg = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(cfg, dict):
            return
        fx = float(cfg.get("fx", 0.0))
        fy = float(cfg.get("fy", 0.0))
        fz = float(cfg.get("fz", 0.0))
        dur = float(cfg.get("duration_s", 0.0))
        if dur > 0.0:
            self.plant.schedule_push((fx, fy, fz), duration_s=dur)
        else:
            self.plant.apply_wrench(force=(fx, fy, fz))
        self._record_event(
            {
                "t_mono_ns": clock_ns(),
                "sim_time_ns": sim_ns,
                "src": "sim-bridge",
                "event": "WIND_PUSH",
                "fault_id": None,
                "tier": None,
                "force": [fx, fy, fz],
                "duration_s": dur,
            }
        )

    def _capture_blackbox_on_watchdog(self, sim_ns: int, fault_id: Any) -> None:
        kev_out: Path | None = None
        if self._blackbox_kev_path is not None:
            if self._blackbox_captures == 0:
                kev_out = self._blackbox_kev_path
            else:
                kev_out = self._blackbox_kev_path.with_name(
                    f"{self._blackbox_kev_path.stem}-{self._blackbox_captures + 1}"
                    f"{self._blackbox_kev_path.suffix}"
                )
        try:
            bb = ktrace_mod.extract_on_qmp_watchdog(self.bridge._buf, kev_out)
        except (OSError, ValueError, struct.error):
            return
        if bb is None:
            return
        self._blackbox_captures += 1
        self._record_event(
            {
                "t_mono_ns": clock_ns(),
                "sim_time_ns": sim_ns,
                "src": "sim-bridge",
                "event": "HOST_BLACKBOX_AUTOPSY",
                "fault_id": fault_id,
                "tier": 3,
                "label": "QEMU/KVM nested in WSL2",
                **bb,
            }
        )

    def _drain_evring(self, sim_ns: int) -> None:
        ev_read = self.bridge.read_events()
        if ev_read.resynced:
            self.evring_resyncs += 1
            self._record_event(
                {
                    "t_mono_ns": clock_ns(),
                    "sim_time_ns": sim_ns,
                    "src": "sim-bridge",
                    "event": "EVRING_RESYNC",
                    "fault_id": None,
                    "tier": None,
                    "skipped_bytes": ev_read.skipped_bytes,
                }
            )
        if not ev_read.records:
            return

        (g_s,) = struct.unpack_from(
            "<Q", self.bridge._buf, abi.OFF_SYNC + abi.SYNC_OFFSETS["guest_mono_ns"]
        )
        h_s = clock_ns()

        for raw in ev_read.records:
            self.evring_records += 1
            parsed: dict[str, Any] | None = None
            try:
                obj = json.loads(raw.decode("utf-8"))
                if isinstance(obj, dict):
                    parsed = obj
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None

            if parsed is None:
                self.evring_bad_json += 1
                rec: dict[str, Any] = {
                    "event": "GUEST_TEXT",
                    "text": raw.decode("utf-8", errors="replace"),
                }
            else:
                rec = dict(parsed)

            raw_guest_t = rec.pop("t_mono_ns", None)
            t_guest_ns: int | None = (
                raw_guest_t
                if isinstance(raw_guest_t, int) and not isinstance(raw_guest_t, bool)
                else None
            )
            t_host_ns = clock_ns()

            if (
                t_guest_ns is not None
                and g_s > 0
                and abs(t_guest_ns - g_s) <= 1_000_000_000
            ):
                t_guest_host_ns: int | None = h_s + (t_guest_ns - g_s)
            else:
                t_guest_host_ns = None

            raw_src = rec.get("src")
            src = raw_src if isinstance(raw_src, str) and len(raw_src) > 0 else "guest"

            rec["t_mono_ns"] = t_host_ns
            rec["t_guest_ns"] = t_guest_ns
            rec["t_guest_host_ns"] = t_guest_host_ns
            rec["sim_time_ns"] = sim_ns
            rec["src"] = src
            rec["via"] = "evring"
            rec.setdefault("fault_id", None)
            rec.setdefault("tier", None)

            self._record_event(rec)

    def step(self) -> tuple[float, float, float, float]:
        """Execute one 1 ms host safety + physics + bridge cycle."""
        trace = self._trace
        t_host_start_ns = clock_ns() if trace is not None else 0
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
        prev_missed = self.esc.missed_frames
        self.esc.step(
            sim_time_ns=sim_ns,
            motors=cmd_motors,
            guest_seq=guest_seq,
            safe_state_req=safe_req,
            tilt_deg=self.plant.tilt_deg(),
        )
        if self.esc.fresh_cmds > prev_fresh and cmd is not None:
            self._record_age_and_interarrival(
                age_frames=current_frame - int(cmd.heartbeat),
                guest_mono_ns=int(cmd.guest_mono_ns),
                sim_ns=sim_ns,
            )

        # 3. Drain QMP events (non-blocking) and guest event ring.
        self._drain_qmp(sim_ns)
        self._drain_evring(sim_ns)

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
            if not self.safe.engaged or self._safe_engaged_entry != self.esc.safe_entries:
                self.safe.engage(self.plant)
                self._safe_engaged_entry = self.esc.safe_entries
            motors = self.safe.compute_motors(self.plant.state(), dt)
        else:
            if self.safe.engaged:
                self.safe.disengage()
            motors = self.esc.motors

        motors_sent = (
            float(motors[0]),
            float(motors[1]),
            float(motors[2]),
            float(motors[3]),
        )
        self.last_motors = motors
        if (
            self._wind_trigger_path is not None
            and self.steps % (self._stats_stride if self._stats_stride > 0 else 100) == 0
        ):
            self._poll_wind_trigger(sim_ns)
        self.plant.set_motors(motors)
        self.plant.step(1)
        step_mono_ns = clock_ns()
        self.steps += 1

        if trace is not None:
            trace.extend((
                self.steps - 1, sim_ns, t_host_start_ns, step_mono_ns, int(hdr["host_seq"]),
                -1 if guest_seq is None else int(guest_seq),
                -1 if cmd is None else int(cmd.heartbeat),
                -1 if cmd is None else int(cmd.guest_mono_ns),
                int(self.esc.fresh_cmds > prev_fresh), self.esc.missed_frames - prev_missed,
                self.esc.stale_ns, STEP_TRACE_MODES[self.esc.mode],
            ))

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

        if (
            self._traj_file is not None
            and self._traj_stride > 0
            and self.steps % self._traj_stride == 0
        ):
            qpos = self.plant.data.joint("root").qpos
            traj_rec = {
                "sim_time_ns": self.plant.time_ns(),
                "t_mono_ns": step_mono_ns,
                "qpos": [float(qpos[i]) for i in range(7)],
                "motors_applied": list(motors_sent),
                "mode": str(self.esc.mode),
            }
            self._traj_file.write(json.dumps(traj_rec, separators=(",", ":")) + "\n")
            self._traj_lines_written += 1
            if self._traj_lines_written % 250 == 0:
                self._traj_file.flush()

        # 6. Publish latest plant state into shared memory and periodic STATS.
        if self.steps % self.publish_every == 0:
            self.bridge.write_state(self.plant.state())
        if self._stats_stride > 0 and self.steps % self._stats_stride == 0:
            self._emit_stats(self.plant.time_ns())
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

        self.write_step_trace()
        return self.metrics()

    def metrics(self) -> dict[str, Any]:
        """Build final summary metrics dictionary."""
        esc_st = self.esc.stats()
        st_final = self.plant.state()
        label = self._current_label()

        return {
            "tool": "sim_bridge.py",
            "label": label,
            "mujoco_version": mujoco.__version__,
            "python_version": platform.python_version(),
            "fake_wdt_emulation": self.fake_wdt_ms > 0.0,
            "fake_wdt_ms": self.fake_wdt_ms,
            "seconds": round(self.steps * self.plant.dt, 6),
            "steps": self.steps,
            "publish_every": self.publish_every,
            "publish_hz": round(1.0 / (self.plant.dt * self.publish_every), 3),
            "esc_mode": esc_st["mode"],
            "esc_cmd_period_ms": esc_st["cmd_period_ms"],
            "esc_arm_gap_ms": esc_st["arm_gap_ms"],
            "esc_stale_ms": esc_st["stale_safe_ms"],
            "fresh_cmds": esc_st["fresh_cmds"],
            "missed_frames": esc_st["missed_frames"],
            "max_stale_ms": esc_st["max_stale_ms"],
            "unsafe_cmds": esc_st["unsafe_cmds"],
            "safe_entries": esc_st["safe_entries"],
            "stale_safe_entries": esc_st["stale_safe_entries"],
            "handbacks": esc_st["handbacks"],
            "rearms": esc_st["rearms"],
            "cmd_age_frames": self._age_summary_from_hist(),
            "host_overruns": self.host_overruns,
            "evring_records": self.evring_records,
            "evring_resyncs": self.evring_resyncs,
            "evring_bad_json": self.evring_bad_json,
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


def _wait_tcp_listening(host: str, port: int, timeout_s: float = 3.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.1):
                return True
        except OSError:
            time.sleep(0.03)
    return False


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
        "--stats-ms",
        type=float,
        default=100.0,
        metavar="MS",
        help="emit STATS JSONL events every MS of sim time (default: 100; 0 = off)",
    )
    parser.add_argument(
        "--publish-every",
        type=int,
        default=1,
        metavar="N",
        help="publish a state frame every N physics steps (default 1 = 1 kHz; use 2 for a QNX guest: 500 Hz, docs/decisions.md GATE-01)",
    )
    parser.add_argument(
        "--arm-gap-ms",
        type=float,
        default=None,
        metavar="MS",
        help="maximum gap in ms between fresh valid commands while arming/re-arming "
        "(default: ESC default at --publish-every 1, else 3x command period)",
    )
    parser.add_argument(
        "--esc-stale-ms",
        type=float,
        default=DEFAULT_ESC_STALE_MS,
        metavar="MS",
        help="ESC command-staleness timeout in ms before entering SAFE independently "
        "(default: 300; 0 = off; must be < 500 per docs/decisions.md HANG-01)",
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
        "--dashboard",
        nargs="?",
        const=8765,
        default=None,
        type=int,
        metavar="PORT",
        help="spawn host/dashboard/dashboard.py on PORT (default: 8765)",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="with --dashboard, open the dashboard URL in the default browser",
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
    parser.add_argument(
        "--record-traj",
        metavar="PATH",
        help="write quadrotor trajectory JSONL (qpos, motors, mode, t_mono_ns) to PATH",
    )
    parser.add_argument(
        "--record-traj-ms",
        type=float,
        default=4.0,
        metavar="MS",
        help="trajectory sampling period in ms of sim time (default: 4.0)",
    )
    parser.add_argument(
        "--step-trace",
        metavar="PATH",
        help="write one row per 1 ms host step (host/sim time, command seq/heartbeat, fresh/missed, "
        "stale) to PATH when the run ends; off by default (see STEP_TRACE_COLUMNS)",
    )
    parser.add_argument(
        "--blackbox-kev",
        metavar="PATH",
        help="when devp-ivshmem -T is active, write the < 5 ms QMP WATCHDOG .kev capture to PATH "
        "(defaults to watchdog-bite.kev next to --log)",
    )
    parser.add_argument(
        "--wind-trigger",
        metavar="PATH",
        help="optional JSON trigger file polled periodically to apply a plant wind push; off by default",
    )
    args = parser.parse_args(argv)
    esc_stale_ms = validate_esc_stale_ms(args.esc_stale_ms)

    shm_file: Any = None
    mm: mmap.mmap | None = None
    br: abi.Bridge | None = None
    qmp_client: qmp_watch.QmpClient | None = None
    log_fp: TextIO | None = None
    traj_fp: TextIO | None = None
    auto_temp_log: Path | None = None
    guest_proc: subprocess.Popen[Any] | None = None
    dash_proc: subprocess.Popen[Any] | None = None
    sb: SimBridge | None = None

    try:
        shm_file, mm = open_shm_file(args.shm, abi.SHM_SIZE)
        br = abi.Bridge(mm)

        effective_log_path: Path | None = None
        if args.log:
            effective_log_path = Path(args.log)
        elif args.dashboard is not None:
            effective_log_path = (
                Path(tempfile.gettempdir()) / f"tether_bridge_{os.getpid()}.jsonl"
            )
            auto_temp_log = effective_log_path

        if effective_log_path is not None:
            effective_log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fp = open(effective_log_path, "w", encoding="utf-8")

        if args.record_traj:
            traj_path = Path(args.record_traj)
            traj_path.parent.mkdir(parents=True, exist_ok=True)
            traj_fp = open(traj_path, "w", encoding="utf-8")

        if args.qmp:
            qmp_client = qmp_watch.QmpClient(qmp_watch.connect(args.qmp, timeout=5.0))
            qmp_client.handshake(timeout=5.0)

        plant = plant_mod.QuadPlant()
        publish_every = int(args.publish_every)
        if publish_every < 1:
            raise ValueError(f"--publish-every must be >= 1, got {publish_every}")
        cmd_period_ns = publish_every * int(round(plant.dt * 1e9))
        if args.arm_gap_ms is not None:
            if args.arm_gap_ms <= 0.0:
                raise ValueError(f"--arm-gap-ms must be > 0, got {args.arm_gap_ms}")
            arm_gap_ns: int | None = int(round(args.arm_gap_ms * 1_000_000.0))
        elif publish_every == 1:
            arm_gap_ns = None
        else:
            arm_gap_ns = 3 * cmd_period_ns

        effective_kev_path: Path | None = None
        if args.blackbox_kev:
            effective_kev_path = Path(args.blackbox_kev)
        elif effective_log_path is not None:
            effective_kev_path = effective_log_path.parent / "watchdog-bite.kev"

        sb = SimBridge(
            plant=plant,
            bridge=br,
            qmp=qmp_client,
            fake_wdt_ms=float(args.fake_wdt_ms),
            stats_ms=float(args.stats_ms),
            log_file=log_fp,
            traj_file=traj_fp,
            record_traj_ms=float(args.record_traj_ms),
            print_modes=True,
            publish_every=publish_every,
            esc_cmd_period_ns=cmd_period_ns,
            esc_arm_gap_ns=arm_gap_ns,
            esc_stale_ms=esc_stale_ms,
            step_trace_path=args.step_trace,
            blackbox_kev_path=effective_kev_path,
            wind_trigger_path=args.wind_trigger,
        )

        # Publish initial state before any guest or dashboard starts so frame 1 is ready.
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        if args.dashboard is not None:
            assert effective_log_path is not None
            dash_port = int(args.dashboard)
            dash_script = _HERE.parents[0] / "dashboard" / "dashboard.py"
            dash_cmd = [
                sys.executable,
                str(dash_script),
                "--shm",
                str(args.shm),
                "--log",
                str(effective_log_path),
                "--port",
                str(dash_port),
            ]
            dash_proc = subprocess.Popen(
                dash_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            dash_url = f"http://127.0.0.1:{dash_port}/"
            _wait_tcp_listening("127.0.0.1", dash_port, timeout_s=3.0)
            print(f"[sim_bridge] Dashboard: {dash_url}", file=sys.stderr, flush=True)
            if args.open_browser:
                webbrowser.open(dash_url)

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
        _terminate_proc(dash_proc)
        if sb is not None:
            sb.close()
        if qmp_client is not None:
            try:
                qmp_client.close()
            except OSError:
                pass
        if traj_fp is not None:
            traj_fp.flush()
            traj_fp.close()
        if log_fp is not None:
            log_fp.close()
        if auto_temp_log is not None:
            try:
                auto_temp_log.unlink(missing_ok=True)
            except OSError:
                pass
        if br is not None:
            br.release()
        if mm is not None:
            mm.close()
        if shm_file is not None:
            shm_file.close()


if __name__ == "__main__":
    sys.exit(main())
