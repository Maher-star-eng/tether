#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Read-only TETHER telemetry dashboard server (stdlib only; separate process).

Reads two host inputs without ever mutating simulation state:
  1. Shared-memory file mapped with mmap.ACCESS_READ (seqlocked via struct.unpack_from).
  2. JSON Lines event log written by sim_bridge.py --log (followed like tail -F).

Serves an offline 1920x1080 scope UI at /, /api/snapshot, and /stream (SSE).
"""
from __future__ import annotations

import argparse
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mmap
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
if str(_BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(_BRIDGE_DIR))

import abi  # noqa: E402

STATIC_DIR: Path = _HERE / "static"
STATIC_WHITELIST: dict[str, tuple[str, str]] = {
    "index.html": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "application/javascript; charset=utf-8"),
    "style.css": ("style.css", "text/css; charset=utf-8"),
}

POLL_SLEEP_S: float = 0.0002
WAITING_RETRY_S: float = 1.0
TAIL_SLEEP_S: float = 0.025
SSE_TRACE_INTERVAL_S: float = 0.025
SSE_STATUS_INTERVAL_S: float = 1.0
MAX_SNAPSHOT_EVENTS: int = 200
MAX_GUEST_EVENTS: int = 20
MAX_STREAM_RING: int = 2048


def default_shm_path() -> Path:
    if os.name == "nt":
        return Path(tempfile.gettempdir()) / "tether_shm.bin"
    return Path("/dev/shm/tether")


def validate_bind_host(host: str, allow_remote: bool) -> None:
    if host != "127.0.0.1" and not allow_remote:
        raise ValueError(
            f"refusing non-loopback --host {host!r} without --allow-remote (default: 127.0.0.1)"
        )


def tilt_deg_from_quat(qw: float, qx: float, qy: float, qz: float) -> float:
    norm2 = qw * qw + qx * qx + qy * qy + qz * qz
    if norm2 <= 0.0:
        return 0.0
    cos_t = 1.0 - 2.0 * (qx * qx + qy * qy) / norm2
    cos_t = max(-1.0, min(1.0, cos_t))
    return math.degrees(math.acos(cos_t))


def read_header_ro(buf: mmap.mmap | bytes | memoryview) -> dict[str, int]:
    magic, version, host_seq, guest_seq, flags, _ = struct.unpack_from(
        abi.HDR_FMT, buf, abi.OFF_HDR
    )
    return {
        "magic": int(magic),
        "version": int(version),
        "host_seq": int(host_seq),
        "guest_seq": int(guest_seq),
        "flags": int(flags),
    }


def read_state_ro(
    buf: mmap.mmap | bytes | memoryview,
) -> tuple[abi.State, int] | None:
    """Read-only seqlocked read of struct tether_state using struct.unpack_from."""
    seq_off = abi.OFF_HDR + abi.HDR_OFFSETS["host_seq"]
    for _ in range(abi.SEQ_READ_TRIES):
        (s1,) = struct.unpack_from("<Q", buf, seq_off)
        if s1 & 1:
            continue
        vals = struct.unpack_from(abi.STATE_FMT, buf, abi.OFF_STATE)
        (s2,) = struct.unpack_from("<Q", buf, seq_off)
        if s1 == s2:
            st = abi.State(
                sim_time_ns=int(vals[0]),
                pos=(float(vals[1]), float(vals[2]), float(vals[3])),
                vel=(float(vals[4]), float(vals[5]), float(vals[6])),
                quat=(float(vals[7]), float(vals[8]), float(vals[9]), float(vals[10])),
                omega=(float(vals[11]), float(vals[12]), float(vals[13])),
            )
            return st, int(s1)
    return None


def read_cmd_ro(
    buf: mmap.mmap | bytes | memoryview,
) -> tuple[abi.Cmd, int] | None:
    """Read-only seqlocked read of struct tether_cmd using struct.unpack_from."""
    seq_off = abi.OFF_HDR + abi.HDR_OFFSETS["guest_seq"]
    for _ in range(abi.SEQ_READ_TRIES):
        (s1,) = struct.unpack_from("<Q", buf, seq_off)
        if s1 & 1:
            continue
        vals = struct.unpack_from(abi.CMD_FMT, buf, abi.OFF_CMD)
        (s2,) = struct.unpack_from("<Q", buf, seq_off)
        if s1 == s2:
            cmd = abi.Cmd(
                guest_mono_ns=int(vals[0]),
                motor=(float(vals[1]), float(vals[2]), float(vals[3]), float(vals[4])),
                heartbeat=int(vals[5]),
            )
            return cmd, int(s1)
    return None


class ReadOnlyShmReader:
    """Manages a strictly read-only mmap (ACCESS_READ) over the shared-memory file."""

    def __init__(self, shm_path: str | Path) -> None:
        self.shm_path = Path(shm_path)
        self._file: Any = None
        self.mm: mmap.mmap | None = None

    def open_if_valid(self) -> bool:
        if self.mm is None:
            if not self.shm_path.is_file():
                return False
            try:
                size = self.shm_path.stat().st_size
                if size < abi.SHM_MIN:
                    return False
                f = open(self.shm_path, "rb")
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            except OSError:
                return False
            self._file = f
            self.mm = mm

        try:
            if len(self.mm) < abi.SHM_MIN:
                self.close()
                return False
            hdr = read_header_ro(self.mm)
        except (OSError, struct.error, ValueError):
            self.close()
            return False

        if hdr["magic"] != abi.MAGIC or hdr["version"] != abi.ABI_VERSION:
            return False
        return True

    def header(self) -> dict[str, int] | None:
        if self.mm is None:
            return None
        return read_header_ro(self.mm)

    def read_state(self) -> tuple[abi.State, int] | None:
        if self.mm is None:
            return None
        return read_state_ro(self.mm)

    def read_cmd(self) -> tuple[abi.Cmd, int] | None:
        if self.mm is None:
            return None
        return read_cmd_ro(self.mm)

    def close(self) -> None:
        if self.mm is not None:
            try:
                self.mm.close()
            except OSError:
                pass
            self.mm = None
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None


class JsonlTailer:
    """Follows a JSON Lines file like `tail -F`, handling partial lines, truncation, and replacement."""

    def __init__(self, log_path: str | Path) -> None:
        self.log_path = Path(log_path)
        self.offset: int = 0
        self._partial: bytes = b""
        self._file_id: tuple[int, int, int] | None = None
        self._was_missing: bool = False
        self.reset_count: int = 0
        self.malformed_lines: int = 0
        self.status: str = "waiting"

    def reset_cursor(self) -> None:
        self.offset = 0
        self._partial = b""
        self.reset_count += 1

    def poll(self) -> list[dict[str, Any]]:
        if not self.log_path.is_file():
            self.status = "waiting"
            self._was_missing = True
            return []

        try:
            st = self.log_path.stat()
        except OSError:
            self.status = "waiting"
            self._was_missing = True
            return []

        # On POSIX, write() updates st_ctime_ns (inode change time), so only use st_ctime_ns
        # on Windows where it represents file creation time.
        win_birth = int(getattr(st, "st_ctime_ns", 0)) if os.name == "nt" else 0
        cur_id = (int(st.st_dev), int(st.st_ino), win_birth)
        if self._file_id is not None and (cur_id != self._file_id or self._was_missing):
            self.reset_cursor()
        elif st.st_size < self.offset:
            self.reset_cursor()
        self._was_missing = False
        self._file_id = cur_id
        self.status = "ok"

        if st.st_size == self.offset:
            return []

        try:
            with open(self.log_path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            self.status = "waiting"
            return []

        if not chunk:
            return []

        data = self._partial + chunk
        lines = data.split(b"\n")
        self._partial = lines.pop()  # Empty b"" if data ended with b"\n", else held partial line.

        records: list[dict[str, Any]] = []
        for raw_line in lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.malformed_lines += 1
                continue
            if not isinstance(obj, dict):
                self.malformed_lines += 1
                continue
            records.append(obj)
        return records


class EventStateTracker:
    """Computes server-side derived state (current mode, last fault episode, reset banner)."""

    def __init__(self) -> None:
        self.current_mode: str = "DISARMED"
        self.mode_since_sim_ns: int = 0
        self.latest_sim_ns: int = 0
        self.safe_phase: str = "IDLE"
        self.label: str = "MuJoCo sim on host"
        self.last_stats: dict[str, Any] | None = None
        self.last_reset: dict[str, Any] | None = None
        self.last_fault: dict[str, Any] | None = None
        self.mode_history: deque[dict[str, Any]] = deque(maxlen=256)
        self.guest_events: deque[dict[str, Any]] = deque(maxlen=MAX_GUEST_EVENTS)
        self.ai: dict[str, Any] | None = None
        self.blackbox: dict[str, Any] | None = None

        self._last_fresh_sim_ns: int | None = None
        self._pending_trigger: dict[str, Any] | None = None
        self._active_episode: dict[str, Any] | None = None

    def _compute_detection_latency_ms(
        self,
        trigger_sim_ns: int,
        ev: dict[str, Any],
    ) -> float | None:
        # Exact definition: trigger sim_time_ns minus sim_time_ns of the last fresh command
        # before the trigger (tracked via last_fresh_sim_ns in STATS/MODE events). Falls back
        # to stale_ms or trigger-time STATS max_stale_ms when replaying minimal synthetic logs.
        lf_ns = ev.get("last_fresh_sim_ns")
        if lf_ns is None:
            lf_ns = self._last_fresh_sim_ns
        if lf_ns is not None and trigger_sim_ns >= int(lf_ns):
            return round((trigger_sim_ns - int(lf_ns)) / 1_000_000.0, 3)
        if "stale_ms" in ev and ev["stale_ms"] is not None:
            return round(float(ev["stale_ms"]), 3)
        if self.last_stats is not None and self.last_stats.get("max_stale_ms") is not None:
            return round(float(self.last_stats["max_stale_ms"]), 3)
        return None

    def apply(self, ev: dict[str, Any]) -> None:
        ev_name = str(ev.get("event", ""))
        src = str(ev.get("src", ""))
        sim_ns_raw = ev.get("sim_time_ns")
        sim_ns = int(sim_ns_raw) if sim_ns_raw is not None else None
        if sim_ns is not None and sim_ns > self.latest_sim_ns:
            self.latest_sim_ns = sim_ns

        if ev_name == "FEATURES":
            # 100 per second: only the advisory warning of flightctl-ai is kept, none of it enters a feed
            if "warn" in ev:
                warn = bool(ev["warn"])
                was = self.ai is not None and self.ai["warn"]
                count = (0 if self.ai is None else self.ai["warnings"]) + int(warn and not was)
                self.ai = {"warn": warn, "p_permille": int(ev.get("warn_p_permille", 0)), "warnings": count}
            return

        if ev.get("via") == "evring":
            self.guest_events.append(dict(ev))

        if ev_name in ("HOST_BLACKBOX_AUTOPSY", "WATCHDOG_AUTOPSY", "PAUSE_AUTOPSY"):
            self.blackbox = {
                "event": ev_name,
                "source": "host-qmp" if ev_name == "HOST_BLACKBOX_AUTOPSY" else "qnx-guest",
                "verdict": str(ev.get("verdict", "UNKNOWN")),
                "bank": ev.get("bank"),
                "culprit": str(ev.get("culprit", "none")),
                "culprit_pid": ev.get("culprit_pid"),
                "culprit_prio": ev.get("culprit_prio"),
                "hog_pm": ev.get("hog_pm"),
                "victim": str(ev.get("victim", "none")),
                "starved_ms": ev.get("starved_ms"),
                "kill_to_bite_ms": ev.get("kill_to_bite_ms"),
                "respawns": ev.get("respawns"),
                "max_gap_ms": ev.get("max_gap_ms"),
                "events_in_gap": ev.get("events_in_gap"),
                "scan_us": ev.get("scan_us"),
                "extract_ms_host": ev.get("extract_ms_host"),
                "buffers": ev.get("buffers"),
                "events": ev.get("events"),
                "kev_file": ev.get("kev_file"),
                "sim_time_s": None if sim_ns is None else round(sim_ns / 1e9, 3),
            }

        if ev.get("last_fresh_sim_ns") is not None:
            self._last_fresh_sim_ns = int(ev["last_fresh_sim_ns"])

        if ev_name == "STATS":
            self.last_stats = ev
            if ev.get("label"):
                self.label = str(ev["label"])
            if ev.get("safe_phase"):
                self.safe_phase = str(ev["safe_phase"])
            if ev.get("mode") and ev["mode"] != self.current_mode:
                self.current_mode = str(ev["mode"])
                if sim_ns is not None:
                    self.mode_since_sim_ns = sim_ns
            return

        if ev_name == "WATCHDOG":
            is_emulation = (src == "fake-wdt") or bool(ev.get("emulation"))
            if "emulation" in str(ev.get("label", "")).lower():
                is_emulation = True
            self.last_reset = {
                "kind": "WATCHDOG",
                "src": src,
                "host_emulation": is_emulation,
                "sim_time_ns": sim_ns,
                "sim_time_s": None if sim_ns is None else round(sim_ns / 1e9, 3),
                "tier": ev.get("tier", 3),
                "fault_id": ev.get("fault_id"),
                "data": ev.get("data"),
            }
            if self.current_mode != "SAFE":
                self._pending_trigger = ev
            return

        if ev_name == "BOOT_CAUSE":
            payload = {
                k: v
                for k, v in ev.items()
                if k not in ("t_mono_ns", "sim_time_ns", "src", "event")
            }
            self.last_reset = {
                "kind": "BOOT_CAUSE",
                "src": src or "guest",
                "host_emulation": False,
                "sim_time_ns": sim_ns,
                "sim_time_s": None if sim_ns is None else round(sim_ns / 1e9, 3),
                "tier": ev.get("tier"),
                "fault_id": ev.get("fault_id"),
                "data": payload,
            }
            return

        if src == "esc" and ev_name == "MODE":
            to_mode = str(ev.get("to", self.current_mode))
            from_mode = str(ev.get("from", self.current_mode))
            self.current_mode = to_mode
            if sim_ns is not None:
                self.mode_since_sim_ns = sim_ns
                self.mode_history.append(
                    {
                        "sim_time_ns": sim_ns,
                        "from": from_mode,
                        "to": to_mode,
                        "tier": ev.get("tier"),
                        "reason": ev.get("reason"),
                    }
                )
            if to_mode != "SAFE":
                self.safe_phase = "IDLE"

            if to_mode == "SAFE":
                trig = self._pending_trigger
                self._pending_trigger = None
                if trig is not None:
                    trig_src = str(trig.get("src", ev.get("reason", "esc")))
                    trig_tier = trig.get("tier") if trig.get("tier") is not None else ev.get("tier")
                    trig_fid = (
                        trig.get("fault_id")
                        if trig.get("fault_id") is not None
                        else ev.get("fault_id")
                    )
                    trig_ns = (
                        int(trig["sim_time_ns"])
                        if trig.get("sim_time_ns") is not None
                        else (sim_ns or 0)
                    )
                    det_ms = self._compute_detection_latency_ms(trig_ns, ev)
                    if det_ms is None:
                        det_ms = self._compute_detection_latency_ms(trig_ns, trig)
                else:
                    trig_src = str(ev.get("reason") or src or "esc")
                    trig_tier = ev.get("tier")
                    trig_fid = ev.get("fault_id")
                    trig_ns = sim_ns or 0
                    det_ms = self._compute_detection_latency_ms(trig_ns, ev)

                episode: dict[str, Any] = {
                    "trigger_src": trig_src,
                    "tier": trig_tier,
                    "fault_id": trig_fid,
                    "trigger_sim_time_ns": trig_ns,
                    "trigger_sim_time_s": round(trig_ns / 1e9, 6),
                    "detection_latency_ms": det_ms,
                    "time_to_touchdown_s": None,
                    "time_to_landed_s": None,
                    "time_to_rearm_s": None,
                    "touchdown_vz_mps": None,
                    "touchdown_tilt_deg": None,
                    "crashed": None,
                }
                self._active_episode = episode
                self.last_fault = dict(episode)

            elif to_mode == "LANDED" and self._active_episode is not None and sim_ns is not None:
                if self._active_episode["time_to_landed_s"] is None:
                    dt_s = round(
                        (sim_ns - int(self._active_episode["trigger_sim_time_ns"])) / 1e9, 6
                    )
                    self._active_episode["time_to_landed_s"] = dt_s
                    self.last_fault = dict(self._active_episode)

            elif (
                from_mode == "LANDED"
                and to_mode == "GUEST"
                and self._active_episode is not None
                and sim_ns is not None
            ):
                if self._active_episode["time_to_rearm_s"] is None:
                    dt_s = round(
                        (sim_ns - int(self._active_episode["trigger_sim_time_ns"])) / 1e9, 6
                    )
                    self._active_episode["time_to_rearm_s"] = dt_s
                    self.last_fault = dict(self._active_episode)
                self._active_episode = None
            return

        if ev_name == "TOUCHDOWN" and self._active_episode is not None:
            td_ns = sim_ns
            if td_ns is None and ev.get("sim_time_s") is not None:
                td_ns = int(round(float(ev["sim_time_s"]) * 1e9))
            if td_ns is not None and self._active_episode["time_to_touchdown_s"] is None:
                self._active_episode["time_to_touchdown_s"] = round(
                    (td_ns - int(self._active_episode["trigger_sim_time_ns"])) / 1e9, 6
                )
            self._active_episode["touchdown_vz_mps"] = ev.get("vz_mps")
            self._active_episode["touchdown_tilt_deg"] = ev.get("tilt_deg")
            self._active_episode["crashed"] = bool(ev.get("crashed", False))
            self.last_fault = dict(self._active_episode)

    def snapshot_derived(self) -> dict[str, Any]:
        return {
            "mode": self.current_mode,
            "mode_since_sim_s": round(self.mode_since_sim_ns / 1e9, 6),
            "sim_time_ns": self.latest_sim_ns,
            "sim_time_s": round(self.latest_sim_ns / 1e9, 6),
            "safe_phase": self.safe_phase,
            "label": self.label,
            "last_fault": None if self.last_fault is None else dict(self.last_fault),
            "last_reset": None if self.last_reset is None else dict(self.last_reset),
            "mode_history": list(self.mode_history),
            "guest_events": list(self.guest_events),
            "ai": None if self.ai is None else dict(self.ai),
            "blackbox": None if self.blackbox is None else dict(self.blackbox),
        }


class DashboardHub:
    """Thread-safe state hub coordinating sampler, log tailer, and HTTP/SSE clients."""

    def __init__(
        self,
        shm_path: str | Path,
        log_path: str | Path,
        trace_s: float = 10.0,
    ) -> None:
        self.shm_path = Path(shm_path)
        self.log_path = Path(log_path)
        self.trace_s = max(0.5, float(trace_s))
        self._trace_window_ns = int(round(self.trace_s * 1_000_000_000.0))

        self.stop_event = threading.Event()
        self._lock = threading.Lock()

        self.reader = ReadOnlyShmReader(self.shm_path)
        self.tailer = JsonlTailer(self.log_path)
        self.tracker = EventStateTracker()

        # Trace samples: (sample_id, sample_list)
        # sample_list = [sim_time_ns, x, y, z, vz, tilt_deg, m0, m1, m2, m3, cmd_age, guest_seq_changed]
        self._trace: deque[tuple[int, list[Any]]] = deque()
        self._next_sample_id: int = 1
        self.bridge_status: str = "waiting"
        self.frames_seen: int = 0
        self.frames_published: int = 0
        self.sampled_pct: float = 0.0
        self.state_read_failures: int = 0
        self.cmd_read_failures: int = 0
        self._first_host_frame: int | None = None
        self._last_host_seq: int = 0
        self._prev_guest_seq: int | None = None

        # Events: non-STATS ring for /api/snapshot + full stream ring for SSE clients.
        self._snapshot_events: deque[dict[str, Any]] = deque(maxlen=MAX_SNAPSHOT_EVENTS)
        self._stream_events: deque[tuple[int, dict[str, Any]]] = deque(maxlen=MAX_STREAM_RING)
        # 10 Hz ESC-applied motor trace for /api/snapshot: [sim_time_ns, mean_u, m0, m1, m2, m3]
        self._applied_trace: deque[list[int | float]] = deque()
        self._next_event_id: int = 1

        self._sampler_thread: threading.Thread | None = None
        self._tailer_thread: threading.Thread | None = None

    def start(self) -> None:
        self._sampler_thread = threading.Thread(target=self._sampler_loop, daemon=True)
        self._tailer_thread = threading.Thread(target=self._tailer_loop, daemon=True)
        self._sampler_thread.start()
        self._tailer_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self._sampler_thread is not None:
            self._sampler_thread.join(timeout=2.0)
        if self._tailer_thread is not None:
            self._tailer_thread.join(timeout=2.0)
        self.reader.close()

    def _sample_once(self) -> str:
        """Poll shared memory once. Returns 'waiting', 'idle', or 'sampled'."""
        if not self.reader.open_if_valid():
            with self._lock:
                self.bridge_status = "waiting"
            return "waiting"

        hdr = self.reader.header()
        if hdr is None or hdr["magic"] != abi.MAGIC or hdr["version"] != abi.ABI_VERSION:
            with self._lock:
                self.bridge_status = "waiting"
            return "waiting"

        with self._lock:
            self.bridge_status = "ok"

        hseq = hdr["host_seq"]
        if hseq == 0 or hseq == self._last_host_seq:
            return "idle"

        got_st = self.reader.read_state()
        if got_st is None:
            with self._lock:
                self.state_read_failures += 1
            return "idle"
        st, st_seq = got_st
        if st_seq == 0 or st_seq == self._last_host_seq:
            return "idle"

        got_cmd = self.reader.read_cmd()
        cur_frame = st_seq // 2

        if st_seq < self._last_host_seq:
            # Shared memory restarted with a new run.
            self._first_host_frame = cur_frame
            self.frames_seen = 0
            self._prev_guest_seq = None
            with self._lock:
                self._trace.clear()

        self._last_host_seq = st_seq
        if self._first_host_frame is None:
            self._first_host_frame = cur_frame

        cmd_failed = False
        if got_cmd is None:
            # Seqlock read failed (guest held guest_seq odd / mid-write): record null, never 0.
            motors: list[float | None] = [None, None, None, None]
            cmd_age: int | None = None
            gseq_changed = False
            cmd_failed = True
        elif got_cmd[1] == 0:
            # No guest command has ever been published yet.
            motors = [None, None, None, None]
            cmd_age = None
            gseq_changed = False
        else:
            cmd, gseq = got_cmd
            motors = [
                round(cmd.motor[0], 4),
                round(cmd.motor[1], 4),
                round(cmd.motor[2], 4),
                round(cmd.motor[3], 4),
            ]
            cmd_age = cur_frame - int(cmd.heartbeat)
            gseq_changed = self._prev_guest_seq is None or gseq != self._prev_guest_seq
            self._prev_guest_seq = gseq

        tilt = tilt_deg_from_quat(*st.quat)
        sample = [
            st.sim_time_ns,
            round(st.pos[0], 4),
            round(st.pos[1], 4),
            round(st.pos[2], 4),
            round(st.vel[2], 4),
            round(tilt, 3),
            motors[0],
            motors[1],
            motors[2],
            motors[3],
            cmd_age,
            gseq_changed,
        ]

        with self._lock:
            if cmd_failed:
                self.cmd_read_failures += 1
            if self._trace and st.sim_time_ns < self._trace[-1][1][0]:
                self._trace.clear()
            self.frames_seen += 1
            self.frames_published = max(1, cur_frame - self._first_host_frame + 1)
            self.sampled_pct = round(
                100.0 * min(1.0, self.frames_seen / self.frames_published), 1
            )
            sid = self._next_sample_id
            self._next_sample_id += 1
            self._trace.append((sid, sample))
            cutoff_ns = st.sim_time_ns - self._trace_window_ns
            while self._trace and self._trace[0][1][0] < cutoff_ns:
                self._trace.popleft()
        return "sampled"

    def _sampler_loop(self) -> None:
        while not self.stop_event.is_set():
            outcome = self._sample_once()
            if outcome == "waiting":
                self.stop_event.wait(WAITING_RETRY_S)
            else:
                time.sleep(POLL_SLEEP_S)

    def _record_applied_point(self, sim_ns: int, motors: list[float]) -> None:
        if self._applied_trace and sim_ns < int(self._applied_trace[-1][0]) - 500_000_000:
            self._applied_trace.clear()
        mean_u = round(sum(motors) / 4.0, 4)
        pt: list[int | float] = [
            sim_ns,
            mean_u,
            round(motors[0], 4),
            round(motors[1], 4),
            round(motors[2], 4),
            round(motors[3], 4),
        ]
        if self._applied_trace and int(self._applied_trace[-1][0]) == sim_ns:
            self._applied_trace[-1] = pt
        elif not self._applied_trace or sim_ns > int(self._applied_trace[-1][0]):
            self._applied_trace.append(pt)
        # Keep 1 s of pre-window margin so the left edge of the 10 s scope has an active step level.
        cutoff_ns = sim_ns - self._trace_window_ns - 1_000_000_000
        while self._applied_trace and int(self._applied_trace[0][0]) < cutoff_ns:
            self._applied_trace.popleft()

    def _tailer_loop(self) -> None:
        while not self.stop_event.is_set():
            was_resets = self.tailer.reset_count
            recs = self.tailer.poll()
            if recs or self.tailer.reset_count != was_resets:
                with self._lock:
                    if self.tailer.reset_count != was_resets:
                        self.tracker = EventStateTracker()
                        self._snapshot_events.clear()
                        self._applied_trace.clear()
                    for rec in recs:
                        self.tracker.apply(rec)
                        ev_name = rec.get("event")
                        sim_raw = rec.get("sim_time_ns")
                        if ev_name == "STATS":
                            ma = rec.get("motors_applied")
                            if (
                                sim_raw is not None
                                and isinstance(ma, list)
                                and len(ma) == 4
                            ):
                                self._record_applied_point(
                                    int(sim_raw), [float(x) for x in ma]
                                )
                        elif ev_name == "FEATURES":
                            continue
                        else:
                            self._snapshot_events.append(rec)
                            if (
                                rec.get("src") == "esc"
                                and ev_name == "MODE"
                                and rec.get("to") in ("LANDED", "DISARMED")
                                and sim_raw is not None
                            ):
                                self._record_applied_point(
                                    int(sim_raw), [0.0, 0.0, 0.0, 0.0]
                                )
                        eid = self._next_event_id
                        self._next_event_id += 1
                        self._stream_events.append((eid, rec))
            self.stop_event.wait(TAIL_SLEEP_S)

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "bridge": self.bridge_status,
                "frames_seen": self.frames_seen,
                "frames_published": self.frames_published,
                "sampled_pct": self.sampled_pct,
                "state_read_failures": self.state_read_failures,
                "cmd_read_failures": self.cmd_read_failures,
                "log": self.tailer.status,
                "malformed_lines": self.tailer.malformed_lines,
                "derived": self.tracker.snapshot_derived(),
                "guest_events": list(self.tracker.guest_events),
            }

    def snapshot_dict(self) -> dict[str, Any]:
        with self._lock:
            last_sid = self._next_sample_id - 1
            last_eid = self._next_event_id - 1
            return {
                "status": {
                    "bridge": self.bridge_status,
                    "frames_seen": self.frames_seen,
                    "frames_published": self.frames_published,
                    "sampled_pct": self.sampled_pct,
                    "state_read_failures": self.state_read_failures,
                    "cmd_read_failures": self.cmd_read_failures,
                    "log": self.tailer.status,
                    "malformed_lines": self.tailer.malformed_lines,
                },
                "derived": self.tracker.snapshot_derived(),
                "last_stats": self.tracker.last_stats,
                "events": list(self._snapshot_events),
                "guest_events": list(self.tracker.guest_events),
                "trace": [item[1] for item in self._trace],
                "applied_trace": list(self._applied_trace),
                "cursors": {"sample_id": last_sid, "event_id": last_eid},
            }

    def stream_cursors(self) -> tuple[int, int]:
        with self._lock:
            return self._next_sample_id - 1, self._next_event_id - 1

    def poll_stream_deltas(
        self,
        after_sample_id: int,
        after_event_id: int,
    ) -> tuple[list[list[Any]], list[dict[str, Any]], int, int]:
        with self._lock:
            new_samples = [s for sid, s in self._trace if sid > after_sample_id]
            new_events = [ev for eid, ev in self._stream_events if eid > after_event_id]
            next_sid = self._trace[-1][0] if new_samples else after_sample_id
            next_eid = self._stream_events[-1][0] if new_events else after_event_id
            return new_samples, new_events, next_sid, next_eid


class DashboardHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], hub: DashboardHub) -> None:
        self.hub = hub
        super().__init__(server_address, DashboardRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignore clients that disconnect (browser closed, test probe); report anything else."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class DashboardRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_bytes(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        hub: DashboardHub = self.server.hub  # type: ignore[attr-defined]
        raw_path = self.path.split("?", 1)[0]
        clean_path = urlsplit(raw_path).path

        try:
            if clean_path == "/":
                self._serve_static("index.html")
                return
            if clean_path.startswith("/static/"):
                rel = clean_path[len("/static/") :]
                if "/" in rel or "\\" in rel or ".." in rel or rel not in STATIC_WHITELIST:
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND,
                        "text/plain; charset=utf-8",
                        b"not found\n",
                    )
                    return
                self._serve_static(rel)
                return
            if clean_path == "/api/snapshot":
                payload = json.dumps(hub.snapshot_dict(), separators=(",", ":")).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    payload,
                )
                return
            if clean_path == "/stream":
                self._serve_sse(hub)
                return

            self._send_bytes(
                HTTPStatus.NOT_FOUND,
                "text/plain; charset=utf-8",
                b"not found\n",
            )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def _serve_static(self, name: str) -> None:
        filename, content_type = STATIC_WHITELIST[name]
        file_path = STATIC_DIR / filename
        if not file_path.is_file():
            self._send_bytes(
                HTTPStatus.NOT_FOUND,
                "text/plain; charset=utf-8",
                b"missing static asset\n",
            )
            return
        self._send_bytes(HTTPStatus.OK, content_type, file_path.read_bytes())

    def _serve_sse(self, hub: DashboardHub) -> None:
        self.send_response(int(HTTPStatus.OK))
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sample_cursor, event_cursor = hub.stream_cursors()
        qs = parse_qs(urlsplit(self.path).query)
        if "after_sample" in qs:
            try:
                sample_cursor = max(0, int(qs["after_sample"][0]))
            except ValueError:
                pass
        if "after_event" in qs:
            try:
                event_cursor = max(0, int(qs["after_event"][0]))
            except ValueError:
                pass
        last_status_t = 0.0

        while not hub.stop_event.is_set():
            now = time.perf_counter()
            chunks: list[bytes] = []

            samples, events, sample_cursor, event_cursor = hub.poll_stream_deltas(
                sample_cursor, event_cursor
            )
            if samples:
                msg = json.dumps({"samples": samples}, separators=(",", ":"))
                chunks.append(f"event: trace\ndata: {msg}\n\n".encode("utf-8"))
            has_state_event = False
            for ev in events:
                if ev.get("event") != "STATS":
                    has_state_event = True
                msg = json.dumps(ev, separators=(",", ":"))
                chunks.append(f"event: event\ndata: {msg}\n\n".encode("utf-8"))

            if has_state_event or now - last_status_t >= SSE_STATUS_INTERVAL_S:
                st_msg = json.dumps(hub.status_dict(), separators=(",", ":"))
                chunks.append(f"event: status\ndata: {st_msg}\n\n".encode("utf-8"))
                last_status_t = now

            if chunks:
                self.wfile.write(b"".join(chunks))
                self.wfile.flush()

            hub.stop_event.wait(SSE_TRACE_INTERVAL_S)


def create_server(
    shm_path: str | Path,
    log_path: str | Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_remote: bool = False,
    trace_s: float = 10.0,
) -> DashboardHttpServer:
    validate_bind_host(host, allow_remote)
    hub = DashboardHub(shm_path=shm_path, log_path=log_path, trace_s=trace_s)
    return DashboardHttpServer((host, int(port)), hub)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve the read-only TETHER live telemetry dashboard."
    )
    parser.add_argument(
        "--shm",
        default=str(default_shm_path()),
        help="shared-memory backing file path",
    )
    parser.add_argument(
        "--log",
        required=True,
        metavar="PATH",
        help="JSON Lines event log written by sim_bridge.py --log",
    )
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address (default: 127.0.0.1; remote requires --allow-remote)",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="permit binding --host to non-loopback addresses",
    )
    parser.add_argument(
        "--trace-s",
        type=float,
        default=10.0,
        help="seconds of scope trace retained in memory (default: 10)",
    )
    args = parser.parse_args(argv)

    try:
        validate_bind_host(str(args.host), bool(args.allow_remote))
    except ValueError as exc:
        print(f"dashboard: {exc}", file=sys.stderr)
        return 2

    server = create_server(
        shm_path=args.shm,
        log_path=args.log,
        host=str(args.host),
        port=int(args.port),
        allow_remote=bool(args.allow_remote),
        trace_s=float(args.trace_s),
    )
    actual_host, actual_port = server.server_address[:2]
    server.hub.start()
    print(
        f"[dashboard] Listening on http://{actual_host}:{actual_port}/",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.hub.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
