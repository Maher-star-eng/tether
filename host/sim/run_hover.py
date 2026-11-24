# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Run a closed-loop quadrotor hover scenario on the host and print JSON metrics.

Usage:
  python3 host/sim/run_hover.py [--seconds 10] [--ref X Y Z] [--yaw-deg 0]
                                [--push-n 0] [--view] [--json PATH]
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import math
from pathlib import Path
import platform
import sys
import tempfile
import time
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import mujoco  # noqa: E402

import hover_c  # noqa: E402
import plant as plant_mod  # noqa: E402

PUSH_START_S: float = 5.0
PUSH_DURATION_S: float = 0.2
SAT_EPS: float = 1e-6
VIEW_SYNC_STRIDE: int = 16  # ~62.5 Hz viewer refresh at 1 kHz physics


def _pos_err(pos: tuple[float, float, float], ref: tuple[float, float, float]) -> float:
    dx = pos[0] - ref[0]
    dy = pos[1] - ref[1]
    dz = pos[2] - ref[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _yaw_err_deg(quat: tuple[float, float, float, float], ref_yaw: float) -> float:
    qw, qx, qy, qz = quat
    r00 = 1.0 - 2.0 * (qy * qy + qz * qz)
    r10 = 2.0 * (qx * qy + qw * qz)
    yaw = math.atan2(r10, r00)
    err = math.atan2(math.sin(ref_yaw - yaw), math.cos(ref_yaw - yaw))
    return abs(math.degrees(err))


def run_scenario(
    seconds: float,
    ref_pos: tuple[float, float, float],
    yaw_deg: float,
    push_n: float,
    view: bool,
) -> dict[str, Any]:
    if seconds <= 0.0:
        raise ValueError(f"--seconds must be > 0, got {seconds}")

    p = plant_mod.QuadPlant()
    dt = p.dt
    total_steps = max(1, int(round(seconds / dt)))
    settle_s = min(6.0, 0.6 * seconds)
    settle_step = int(round(settle_s / dt))
    push_start_step = int(round(PUSH_START_S / dt))
    push_end_step = int(round((PUSH_START_S + PUSH_DURATION_S) / dt))
    ref_yaw = math.radians(yaw_deg)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        lib_path = hover_c.build_lib(Path(tmp))
        ctl = hover_c.HoverController(lib_path, p.params())
        p.reset()
        ctl.reset()

        sat_low = [0, 0, 0, 0]
        sat_high = [0, 0, 0, 0]
        sat_any_steps = 0
        max_tilt = 0.0
        max_err_after_settle = 0.0
        settled_samples = 0
        push_active = False
        steps_executed = 0

        if view:
            import mujoco.viewer

            viewer_cm: Any = mujoco.viewer.launch_passive(p.model, p.data)
        else:
            viewer_cm = nullcontext(None)

        with viewer_cm as viewer:
            wall_start = time.perf_counter()
            for step_idx in range(total_steps):
                if viewer is not None and not viewer.is_running():
                    break

                want_push = (
                    push_n != 0.0
                    and push_start_step <= step_idx < push_end_step
                )
                if want_push and not push_active:
                    p.apply_wrench(force=(push_n, 0.0, 0.0), torque=(0.0, 0.0, 0.0))
                    push_active = True
                elif not want_push and push_active:
                    p.clear_wrench()
                    push_active = False

                u = ctl.step(p.state(), ref_pos, ref_yaw, dt)
                step_sat = False
                for m_idx, val in enumerate(u):
                    if val <= SAT_EPS:
                        sat_low[m_idx] += 1
                        step_sat = True
                    elif val >= 1.0 - SAT_EPS:
                        sat_high[m_idx] += 1
                        step_sat = True
                if step_sat:
                    sat_any_steps += 1

                p.set_motors(u)
                p.step(1)
                steps_executed += 1

                err = _pos_err(p.state().pos, ref_pos)
                tilt = p.tilt_deg()
                max_tilt = max(max_tilt, tilt)
                if step_idx + 1 >= settle_step:
                    max_err_after_settle = max(max_err_after_settle, err)
                    settled_samples += 1

                if viewer is not None and (
                    step_idx % VIEW_SYNC_STRIDE == 0 or step_idx + 1 == total_steps
                ):
                    viewer.sync()
                    target_wall = wall_start + (step_idx + 1) * dt
                    rem = target_wall - time.perf_counter()
                    if rem > 0.0:
                        time.sleep(rem)

            if push_active:
                p.clear_wrench()

    st_final = p.state()
    final_err = _pos_err(st_final.pos, ref_pos)
    final_yaw_err = _yaw_err_deg(st_final.quat, ref_yaw)
    if settled_samples == 0:
        max_err_after_settle = final_err

    return {
        "tool": "run_hover.py",
        "label": "MuJoCo sim on host",
        "mujoco_version": mujoco.__version__,
        "python_version": platform.python_version(),
        "seconds": round(steps_executed * dt, 6),
        "steps": steps_executed,
        "ref_pos": [ref_pos[0], ref_pos[1], ref_pos[2]],
        "yaw_deg": yaw_deg,
        "push_n": push_n,
        "settle_time_s": round(settle_s, 3),
        "final_error_m": round(final_err, 6),
        "final_yaw_error_deg": round(final_yaw_err, 4),
        "max_error_after_settling_m": round(max_err_after_settle, 6),
        "max_tilt_deg": round(max_tilt, 4),
        "motor_saturation_counts": {
            "low": sat_low,
            "high": sat_high,
            "total_motor_events": sum(sat_low) + sum(sat_high),
            "steps_with_any_motor_saturated": sat_any_steps,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run closed-loop quadrotor hover simulation and emit JSON metrics."
    )
    parser.add_argument("--seconds", type=float, default=10.0, help="simulation duration in s")
    parser.add_argument(
        "--ref",
        nargs=3,
        type=float,
        default=[0.0, 0.0, 1.0],
        metavar=("X", "Y", "Z"),
        help="reference position in world frame (m)",
    )
    parser.add_argument("--yaw-deg", type=float, default=0.0, help="reference yaw in degrees")
    parser.add_argument(
        "--push-n",
        type=float,
        default=0.0,
        help="world-x disturbance force (N) applied at t = 5.0 s for 0.2 s",
    )
    parser.add_argument(
        "--view",
        action="store_true",
        help="open interactive MuJoCo passive viewer paced to real time",
    )
    parser.add_argument("--json", metavar="PATH", help="also write the JSON line to PATH")
    args = parser.parse_args(argv)

    ref_tuple = (float(args.ref[0]), float(args.ref[1]), float(args.ref[2]))
    metrics = run_scenario(
        seconds=float(args.seconds),
        ref_pos=ref_tuple,
        yaw_deg=float(args.yaw_deg),
        push_n=float(args.push_n),
        view=bool(args.view),
    )
    line = json.dumps(metrics)
    print(line)
    if args.json:
        out_path = Path(args.json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(line + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
