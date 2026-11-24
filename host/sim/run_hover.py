# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Run a closed-loop quadrotor hover scenario on the host and print JSON metrics.

Usage:
  python3 host/sim/run_hover.py [--seconds 10] [--ref X Y Z] [--yaw-deg 0]
                                [--push-n 0] [--push-every S] [--view]
                                [--start-delay 3.0] [--exit-when-done] [--json PATH]
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from contextlib import nullcontext
import ctypes
import json
import math
import os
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
DEFAULT_START_DELAY_S: float = 3.0
SAT_EPS: float = 1e-6
VIEW_SYNC_STRIDE: int = 16  # ~62.5 Hz viewer refresh at 1 kHz physics
SW_MAXIMIZE: int = 3
VK_MENU: int = 0x12
KEYEVENTF_KEYUP: int = 0x0002


def _focus_viewer_window(timeout_s: float = 3.0) -> bool:
    """Best-effort on Windows: maximize and foreground the MuJoCo viewer window."""
    if sys.platform != "win32":
        return False
    try:
        from ctypes import wintypes

        hwnd_t = ctypes.c_void_p
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd_t, wintypes.LPARAM)

        user32.EnumWindows.argtypes = [enum_proc_t, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = hwnd_t
        user32.IsWindowVisible.argtypes = [hwnd_t]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [hwnd_t]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [hwnd_t, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [
            hwnd_t,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.ShowWindow.argtypes = [hwnd_t, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [hwnd_t]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [hwnd_t]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = hwnd_t
        user32.keybd_event.argtypes = [
            wintypes.BYTE,
            wintypes.BYTE,
            wintypes.DWORD,
            ctypes.c_size_t,
        ]
        user32.keybd_event.restype = None
        user32.AttachThreadInput.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.BOOL,
        ]
        user32.AttachThreadInput.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        my_pid = os.getpid()
        deadline = time.perf_counter() + max(0.0, timeout_s)

        while True:
            own_matches: list[tuple[int, str]] = []
            any_matches: list[tuple[int, str]] = []

            @enum_proc_t
            def _visit(hwnd: int | None, _lparam: int) -> bool:
                if not hwnd or not user32.IsWindowVisible(hwnd):
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                if title.startswith("MuJoCo"):
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if int(pid.value) == my_pid:
                        own_matches.append((int(hwnd), title))
                    else:
                        any_matches.append((int(hwnd), title))
                return True

            user32.EnumWindows(_visit, 0)

            target: tuple[int, str] | None = None
            if own_matches:
                target = own_matches[0]
            elif any_matches:
                target = any_matches[0]
            else:
                for exact_title in ("MuJoCo : tether_quad", "MuJoCo"):
                    found = user32.FindWindowW(None, exact_title)
                    if found and user32.IsWindowVisible(found):
                        target = (int(found), exact_title)
                        break

            if target is not None:
                hwnd_val, win_title = target
                user32.ShowWindow(hwnd_val, SW_MAXIMIZE)

                # Synthesize an Alt tap so Windows grants foreground permission to this process.
                user32.keybd_event(VK_MENU, 0, 0, 0)
                user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
                fg_ok = bool(user32.SetForegroundWindow(hwnd_val))

                fg_now = user32.GetForegroundWindow()
                if not fg_ok or fg_now is None or int(fg_now) != hwnd_val:
                    fg_hwnd = user32.GetForegroundWindow()
                    dummy_pid = wintypes.DWORD(0)
                    fg_tid = (
                        int(user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(dummy_pid)))
                        if fg_hwnd
                        else 0
                    )
                    cur_tid = int(kernel32.GetCurrentThreadId())
                    attached = False
                    if fg_tid != 0 and cur_tid != 0 and fg_tid != cur_tid:
                        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                    try:
                        user32.ShowWindow(hwnd_val, SW_MAXIMIZE)
                        user32.BringWindowToTop(hwnd_val)
                        user32.SetForegroundWindow(hwnd_val)
                    finally:
                        if attached:
                            user32.AttachThreadInput(cur_tid, fg_tid, False)
                    fg_now = user32.GetForegroundWindow()

                in_front = fg_now is not None and int(fg_now) == hwnd_val
                print(
                    f"[run_hover] Viewer window '{win_title}' brought to front: "
                    f"{'yes' if in_front else 'no'}",
                    file=sys.stderr,
                    flush=True,
                )
                return in_front

            if time.perf_counter() >= deadline:
                print(
                    f"[run_hover] Viewer window not found within {timeout_s:.1f}s; "
                    "brought to front: no",
                    file=sys.stderr,
                    flush=True,
                )
                return False

            time.sleep(0.05)
    except Exception as exc:
        print(
            f"[run_hover] Viewer window focus failed ({exc}); brought to front: no",
            file=sys.stderr,
            flush=True,
        )
        return False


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
    seconds: float = 10.0,
    ref_pos: tuple[float, float, float] = (0.0, 0.0, 1.0),
    yaw_deg: float = 0.0,
    push_n: float = 0.0,
    view: bool = False,
    push_every: float = 0.0,
    start_delay: float = DEFAULT_START_DELAY_S,
    exit_when_done: bool = False,
    on_complete: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    if seconds <= 0.0:
        raise ValueError(f"--seconds must be > 0, got {seconds}")
    if push_every < 0.0:
        raise ValueError(f"--push-every must be >= 0, got {push_every}")
    if start_delay < 0.0:
        raise ValueError(f"--start-delay must be >= 0, got {start_delay}")

    p = plant_mod.QuadPlant()
    dt = p.dt
    total_steps = max(1, int(round(seconds / dt)))
    settle_s = min(6.0, 0.6 * seconds)
    settle_step = int(round(settle_s / dt))
    ref_yaw = math.radians(yaw_deg)

    next_push_step: int | None = int(round(PUSH_START_S / dt)) if push_n != 0.0 else None
    push_sign = 1.0
    pushes_scheduled = 0

    def _maybe_trigger_push(flight_step: int, count_metric: bool) -> int:
        nonlocal next_push_step, push_sign, pushes_scheduled
        if next_push_step is None or flight_step != next_push_step:
            return 0
        p.schedule_push((push_sign * push_n, 0.0, 0.0), duration_s=PUSH_DURATION_S)
        push_sign = -push_sign
        pushes_scheduled += 1
        if push_every > 0.0:
            next_push_s = PUSH_START_S + pushes_scheduled * push_every
            next_push_step = int(round(next_push_s / dt))
        else:
            next_push_step = None
        return 1 if count_metric else 0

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
        steps_executed = 0
        pushes = 0

        if view:
            from mujoco import viewer as mj_viewer

            viewer_cm: Any = mj_viewer.launch_passive(p.model, p.data)
        else:
            viewer_cm = nullcontext(None)

        with viewer_cm as viewer:
            if viewer is not None:
                viewer.sync()
                _focus_viewer_window(timeout_s=3.0)

                delay_steps = int(round(start_delay / dt))
                if delay_steps > 0:
                    delay_wall_start = time.perf_counter()
                    for d_idx in range(delay_steps):
                        if not viewer.is_running():
                            break
                        p.set_motors((0.0, 0.0, 0.0, 0.0))
                        p.step(1)
                        if d_idx % VIEW_SYNC_STRIDE == 0 or d_idx + 1 == delay_steps:
                            viewer.sync()
                            target_wall = delay_wall_start + (d_idx + 1) * dt
                            rem = target_wall - time.perf_counter()
                            if rem > 0.0:
                                time.sleep(rem)
                ctl.reset()

            wall_start = time.perf_counter()
            for step_idx in range(total_steps):
                if viewer is not None and not viewer.is_running():
                    break

                pushes += _maybe_trigger_push(step_idx, count_metric=True)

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

            st_final = p.state()
            final_err = _pos_err(st_final.pos, ref_pos)
            final_yaw_err = _yaw_err_deg(st_final.quat, ref_yaw)
            if settled_samples == 0:
                max_err_after_settle = final_err

            metrics: dict[str, Any] = {
                "tool": "run_hover.py",
                "label": "MuJoCo sim on host",
                "mujoco_version": mujoco.__version__,
                "python_version": platform.python_version(),
                "seconds": round(steps_executed * dt, 6),
                "steps": steps_executed,
                "ref_pos": [ref_pos[0], ref_pos[1], ref_pos[2]],
                "yaw_deg": yaw_deg,
                "push_n": push_n,
                "push_every_s": push_every,
                "pushes": pushes,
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

            if on_complete is not None:
                on_complete(metrics)

            if viewer is not None and not exit_when_done and viewer.is_running():
                print(
                    "[run_hover] Scenario finished; holding hover until viewer is closed "
                    "(pass --exit-when-done to exit automatically).",
                    file=sys.stderr,
                    flush=True,
                )
                hold_wall_start = time.perf_counter()
                hold_idx = 0
                while viewer.is_running():
                    _maybe_trigger_push(total_steps + hold_idx, count_metric=False)
                    u = ctl.step(p.state(), ref_pos, ref_yaw, dt)
                    p.set_motors(u)
                    p.step(1)
                    hold_idx += 1
                    if hold_idx % VIEW_SYNC_STRIDE == 0:
                        viewer.sync()
                        target_wall = hold_wall_start + hold_idx * dt
                        rem = target_wall - time.perf_counter()
                        if rem > 0.0:
                            time.sleep(rem)

            p.clear_wrench()

    return metrics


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
        "--push-every",
        type=float,
        default=0.0,
        metavar="S",
        help="repeat the push every S seconds after the first, alternating +x and -x (0 = off)",
    )
    parser.add_argument(
        "--view",
        action="store_true",
        help="open interactive MuJoCo passive viewer paced to real time",
    )
    parser.add_argument(
        "--start-delay",
        type=float,
        default=DEFAULT_START_DELAY_S,
        metavar="S",
        help="in --view mode, hold on the ground with motors off for S seconds before takeoff",
    )
    parser.add_argument(
        "--exit-when-done",
        action="store_true",
        help="in --view mode, close the viewer automatically when --seconds elapses",
    )
    parser.add_argument("--json", metavar="PATH", help="also write the JSON line to PATH")
    args = parser.parse_args(argv)

    def _emit_metrics(m: dict[str, Any]) -> None:
        line = json.dumps(m)
        print(line, flush=True)
        if args.json:
            out_path = Path(args.json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(line + "\n", encoding="utf-8")

    ref_tuple = (float(args.ref[0]), float(args.ref[1]), float(args.ref[2]))
    run_scenario(
        seconds=float(args.seconds),
        ref_pos=ref_tuple,
        yaw_deg=float(args.yaw_deg),
        push_n=float(args.push_n),
        view=bool(args.view),
        push_every=float(args.push_every),
        start_delay=float(args.start_delay),
        exit_when_done=bool(args.exit_when_done),
        on_complete=_emit_metrics,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
