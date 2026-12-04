#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Separate-process host stand-in for the QNX flightctl process.

Maps the shared-memory bridge file and runs the C11 hover controller at 1 kHz
(read_state -> hover_ctl -> write_cmd with heartbeat = state frame), with
optional fault-injection flags for stalls, NaN outputs, and safe_state_req.
"""
from __future__ import annotations

import argparse
import json
import math
import mmap
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
for _p in (str(_HERE), str(_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import abi  # noqa: E402
import hover_c  # noqa: E402

clock_ns = time.perf_counter_ns
PERIOD_NS: int = 1_000_000        # 1 kHz
SLEEP_GUARD_NS: int = 1_500_000
DT: float = 0.001


def _default_shm_path() -> Path:
    if os.name == "nt":
        return Path(tempfile.gettempdir()) / "tether_shm.bin"
    return Path("/dev/shm/tether")


def _in_window(elapsed_s: float, start_s: float | None, duration_s: float) -> bool:
    if start_s is None or duration_s <= 0.0:
        return False
    return start_s <= elapsed_s < (start_s + duration_s)


def run_guest(
    shm_path: Path,
    seconds: float,
    ref_pos: tuple[float, float, float] = (0.0, 0.0, 1.0),
    yaw_deg: float = 0.0,
    stall_at: float | None = None,
    stall_for: float = 0.0,
    nan_at: float | None = None,
    nan_for: float = 0.0,
    safe_req_at: float | None = None,
    lib_path: Path | None = None,
    plant_params: dict[str, Any] | None = None,
    on_new_frame: bool = False,
    emit_events: bool = False,
) -> int:
    if plant_params is None:
        import plant as plant_mod

        prm = plant_mod.QuadPlant().params()
    else:
        prm = plant_params
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if lib_path is None:
        tmp_ctx = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        resolved_lib = hover_c.build_lib(Path(tmp_ctx.name))
    else:
        resolved_lib = lib_path

    try:
        ctl = hover_c.HoverController(resolved_lib, prm)
        ref_yaw = math.radians(yaw_deg)

        with open(shm_path, "r+b") as f:
            size = os.path.getsize(shm_path)
            mm = mmap.mmap(f.fileno(), size)
            br = abi.Bridge(mm)
            try:
                start_ns = clock_ns()
                end_ns = start_ns + int(round(seconds * 1_000_000_000.0))
                deadline_ns = start_ns
                was_stalled = False
                safe_flag_set = False
                last_host_seq: int | None = None
                prev_sim_time_ns: int | None = None

                if emit_events:
                    start_ev = json.dumps(
                        {
                            "t_mono_ns": clock_ns(),
                            "src": "fake-flightctl",
                            "event": "START",
                            "fault_id": None,
                            "tier": None,
                        },
                        separators=(",", ":"),
                    ).encode("utf-8")
                    br.write_event(start_ev)

                while True:
                    now_ns = clock_ns()
                    if now_ns >= end_ns:
                        break
                    elapsed_s = (now_ns - start_ns) / 1_000_000_000.0

                    if safe_req_at is not None and not safe_flag_set and elapsed_s >= safe_req_at:
                        cur_flags = br.header()["flags"]
                        br.set_flags(cur_flags | abi.FLAG_SAFE_STATE_REQ)
                        safe_flag_set = True

                    stalled = _in_window(elapsed_s, stall_at, stall_for)
                    if stalled:
                        was_stalled = True
                    else:
                        if was_stalled:
                            ctl.reset()
                            was_stalled = False
                            prev_sim_time_ns = None
                        got = br.read_state()
                        if got is not None and got[1] > 0:
                            st, host_seq = got
                            if not on_new_frame or host_seq != last_host_seq:
                                if on_new_frame:
                                    if prev_sim_time_ns is not None:
                                        dt_s = (st.sim_time_ns - prev_sim_time_ns) / 1e9
                                        step_dt = dt_s if 0.0 < dt_s <= 0.05 else DT
                                    else:
                                        step_dt = DT
                                    last_host_seq = host_seq
                                    prev_sim_time_ns = st.sim_time_ns
                                else:
                                    step_dt = DT

                                frame = int(host_seq // 2)
                                if _in_window(elapsed_s, nan_at, nan_for):
                                    nan_v = float("nan")
                                    motor = (nan_v, nan_v, nan_v, nan_v)
                                else:
                                    motor = ctl.step(st, ref_pos, ref_yaw, step_dt)
                                br.write_cmd(
                                    abi.Cmd(
                                        guest_mono_ns=clock_ns(),
                                        motor=motor,
                                        heartbeat=frame,
                                    )
                                )

                    deadline_ns += PERIOD_NS
                    now_after = clock_ns()
                    if now_after > deadline_ns + 50_000_000:
                        deadline_ns = now_after
                    elif deadline_ns > now_after:
                        rem_ns = deadline_ns - now_after
                        if rem_ns > SLEEP_GUARD_NS + 500_000:
                            time.sleep((rem_ns - SLEEP_GUARD_NS) / 1_000_000_000.0)
                        while clock_ns() < deadline_ns:
                            pass
            finally:
                br.release()
                mm.close()
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Host stand-in for the QNX 1 kHz flightctl process."
    )
    parser.add_argument(
        "--shm",
        default=str(_default_shm_path()),
        help="shared-memory file path",
    )
    parser.add_argument("--seconds", type=float, default=10.0, help="run duration in s")
    parser.add_argument(
        "--ref",
        nargs=3,
        type=float,
        default=[0.0, 0.0, 1.0],
        metavar=("X", "Y", "Z"),
    )
    parser.add_argument("--yaw-deg", type=float, default=0.0)
    parser.add_argument("--stall-at", type=float, default=None, metavar="S")
    parser.add_argument("--stall-for", type=float, default=0.0, metavar="S")
    parser.add_argument("--nan-at", type=float, default=None, metavar="S")
    parser.add_argument("--nan-for", type=float, default=0.0, metavar="S")
    parser.add_argument("--safe-req-at", type=float, default=None, metavar="S")
    parser.add_argument("--lib", type=Path, default=None, help="prebuilt hover_ctl library")
    parser.add_argument("--params-json", default=None, help="serialized plant params dict")
    parser.add_argument(
        "--on-new-frame",
        action="store_true",
        help="compute and write a command only when host_seq changes (for 500 Hz host)",
    )
    parser.add_argument(
        "--emit-events",
        action="store_true",
        help="write a START JSON event to the shared-memory event ring at startup",
    )
    args = parser.parse_args(argv)

    parsed_params = json.loads(args.params_json) if args.params_json else None
    return run_guest(
        shm_path=Path(args.shm),
        seconds=float(args.seconds),
        ref_pos=(float(args.ref[0]), float(args.ref[1]), float(args.ref[2])),
        yaw_deg=float(args.yaw_deg),
        stall_at=args.stall_at,
        stall_for=float(args.stall_for),
        nan_at=args.nan_at,
        nan_for=float(args.nan_for),
        safe_req_at=args.safe_req_at,
        lib_path=args.lib,
        plant_params=parsed_params,
        on_new_frame=bool(args.on_new_frame),
        emit_events=bool(args.emit_events),
    )


if __name__ == "__main__":
    sys.exit(main())
