#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Derive Fault-Tolerant Time Interval (FTTI) bounds in MuJoCo (plan section C4).

Settled hover state is snapshotted once and restored per trial with MuJoCo 4.0.1
mj_stateSize / mj_getState / mj_setState using mjtState.mjSTATE_INTEGRATION
(includes time, qpos, qvel, 20 ms actuator filter activations act, ctrl, and
solver warmstart; see https://mujoco.readthedocs.io/en/stable/APIreference/APIfunctions.html#mj-getstate
and https://mujoco.readthedocs.io/en/stable/APIreference/APItypes.html#mjtstate).
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import math
from pathlib import Path
import platform
import sys
import tempfile
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_SIM_DIR = _REPO / "host" / "sim"
_BRIDGE_DIR = _REPO / "host" / "bridge"
for _p in (str(_SIM_DIR), str(_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mujoco  # noqa: E402
import numpy as np  # noqa: E402

import hover_c  # noqa: E402
import plant as plant_mod  # noqa: E402
import safe_descent  # noqa: E402

LABEL: str = "MuJoCo sim on host (physics only; no QEMU/QNX timing)"
ALL_MODES: tuple[str, ...] = ("cut_all", "hold_last", "motor0_dead")
SETTLE_S: float = 4.0
OPEN_LOOP_HORIZON_S: float = 10.0
TILT_THRESHOLDS_DEG: tuple[int, ...] = (15, 30, 60, 90)
DRIFT_THRESHOLDS_M: tuple[float, ...] = (0.5, 1.0)

RECOVERY_MAX_VZ_MPS: float = 1.0
RECOVERY_MAX_CONTACT_TILT_DEG: float = 30.0
RECOVERY_POST_CONTACT_HOLD_S: float = 1.0
RECOVERY_POST_CONTACT_MAX_TILT_DEG: float = 45.0


def _fault_motors(
    mode: str,
    hover_cmd: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    if mode == "cut_all":
        return (0.0, 0.0, 0.0, 0.0)
    if mode == "hold_last":
        return hover_cmd
    if mode == "motor0_dead":
        return (0.0, hover_cmd[1], hover_cmd[2], hover_cmd[3])
    raise ValueError(f"unknown fault mode {mode!r}; expected one of {ALL_MODES}")


def _parse_modes(raw_modes: Sequence[str] | None) -> list[str]:
    if not raw_modes:
        return list(ALL_MODES)
    parsed: list[str] = []
    for item in raw_modes:
        for part in item.split(","):
            name = part.strip()
            if not name:
                continue
            if name not in ALL_MODES:
                raise ValueError(f"invalid mode {name!r}; choose from {ALL_MODES}")
            if name not in parsed:
                parsed.append(name)
    return parsed or list(ALL_MODES)


def _snapshot_hover(
    plant: plant_mod.QuadPlant,
    lib_path: Path,
    alt: float,
) -> tuple[np.ndarray, tuple[float, float, float, float]]:
    """Settle C hover controller at (0, 0, alt) for SETTLE_S and capture mjSTATE_INTEGRATION."""
    ctl = hover_c.HoverController(lib_path, plant.params())
    ref = (0.0, 0.0, float(alt))
    plant.reset(pos=ref, yaw=0.0)
    ctl.reset()
    dt = plant.dt
    settle_steps = int(round(SETTLE_S / dt))
    last_cmd = (0.0, 0.0, 0.0, 0.0)
    for _ in range(settle_steps):
        last_cmd = ctl.step(plant.state(), ref, 0.0, dt)
        plant.set_motors(last_cmd)
        plant.step(1)

    spec = int(mujoco.mjtState.mjSTATE_INTEGRATION)
    nstate = mujoco.mj_stateSize(plant.model, spec)
    snap = np.empty(nstate, dtype=np.float64)
    mujoco.mj_getState(plant.model, plant.data, snap, spec)
    return snap, last_cmd


def _restore_snapshot(plant: plant_mod.QuadPlant, snap: np.ndarray) -> None:
    spec = int(mujoco.mjtState.mjSTATE_INTEGRATION)
    plant.clear_wrench()
    mujoco.mj_setState(plant.model, plant.data, snap, spec)
    mujoco.mj_forward(plant.model, plant.data)


def run_open_loop(
    plant: plant_mod.QuadPlant,
    snap: np.ndarray,
    fault_u: tuple[float, float, float, float],
    horizon_s: float = OPEN_LOOP_HORIZON_S,
    wind_n: float = 0.0,
) -> dict[str, Any]:
    """Run open-loop fault for `horizon_s` and record excursion/contact times."""
    _restore_snapshot(plant, snap)
    if wind_n != 0.0:
        plant.apply_wrench(force=(float(wind_n), 0.0, 0.0), torque=(0.0, 0.0, 0.0))
    dt = plant.dt
    st0 = plant.state()
    x0, y0 = st0.pos[0], st0.pos[1]
    steps = int(round(horizon_s / dt))

    tilt_times: dict[str, float | None] = {str(th): None for th in TILT_THRESHOLDS_DEG}
    drift_times: dict[str, float | None] = {str(th): None for th in DRIFT_THRESHOLDS_M}
    first_contact: dict[str, float] | None = None

    for step_idx in range(steps):
        plant.set_motors(fault_u)
        plant.step(1)
        elapsed_s = round((step_idx + 1) * dt, 6)

        st = plant.state()
        tilt = plant.tilt_deg()
        drift = math.hypot(st.pos[0] - x0, st.pos[1] - y0)

        for th in TILT_THRESHOLDS_DEG:
            key = str(th)
            if tilt_times[key] is None and tilt > float(th):
                tilt_times[key] = elapsed_s

        for d_th in DRIFT_THRESHOLDS_M:
            key = str(d_th)
            if drift_times[key] is None and drift > d_th:
                drift_times[key] = elapsed_s

        if first_contact is None and safe_descent.quad_floor_contact(plant):
            first_contact = {
                "time_s": elapsed_s,
                "vz_mps": round(abs(float(st.vel[2])), 6),
                "tilt_deg": round(tilt, 4),
            }

    return {
        "horizon_s": horizon_s,
        "time_to_tilt_deg_s": tilt_times,
        "first_contact": first_contact,
        "time_to_horiz_drift_m_s": drift_times,
    }


def _run_recovery_trial(
    plant: plant_mod.QuadPlant,
    safe: safe_descent.SafeDescent,
    snap: np.ndarray,
    fault_u: tuple[float, float, float, float],
    delay_s: float,
    alt: float,
    wind_n: float = 0.0,
) -> dict[str, Any]:
    """Run one fault-delay + SafeDescent takeover trial and evaluate success."""
    _restore_snapshot(plant, snap)
    if wind_n != 0.0:
        plant.apply_wrench(force=(float(wind_n), 0.0, 0.0), torque=(0.0, 0.0, 0.0))
    dt = plant.dt
    delay_steps = int(round(delay_s / dt))

    # Phase 1: fault open loop for delay_s.
    for step_idx in range(delay_steps):
        plant.set_motors(fault_u)
        plant.step(1)
        if safe_descent.quad_floor_contact(plant):
            st = plant.state()
            return {
                "delay_s": round(delay_s, 6),
                "success": False,
                "reason": "contact_before_takeover",
                "contact_time_from_t0_s": round((step_idx + 1) * dt, 6),
                "contact_vz_mps": round(abs(float(st.vel[2])), 6),
                "contact_tilt_deg": round(plant.tilt_deg(), 4),
                "max_post_contact_tilt_deg": None,
            }

    # Phase 2: SafeDescent takeover at t0 + delay_s.
    safe.engage(plant)
    max_recovery_s = max(10.0, float(alt) / safe_descent.DESCENT_RATE + 5.0)
    max_recovery_steps = int(round(max_recovery_s / dt))
    hold_steps_needed = int(round(RECOVERY_POST_CONTACT_HOLD_S / dt))

    first_contact_step: int | None = None
    contact_vz: float = 0.0
    contact_tilt: float = 0.0
    contact_time_s: float | None = None
    max_post_tilt: float = 0.0
    post_steps = 0

    for r_idx in range(max_recovery_steps):
        u = safe.compute_motors(plant.state(), dt)
        plant.set_motors(u)
        plant.step(1)
        safe.observe_post_step(plant, dt)

        st = plant.state()
        tilt = plant.tilt_deg()
        if first_contact_step is None and safe_descent.quad_floor_contact(plant):
            first_contact_step = r_idx
            contact_time_s = round((delay_steps + r_idx + 1) * dt, 6)
            contact_vz = abs(float(st.vel[2]))
            contact_tilt = tilt

        if first_contact_step is not None:
            max_post_tilt = max(max_post_tilt, tilt)
            post_steps += 1
            if post_steps >= hold_steps_needed:
                break

    if first_contact_step is None or post_steps < hold_steps_needed:
        return {
            "delay_s": round(delay_s, 6),
            "success": False,
            "reason": "no_settled_contact_within_horizon",
            "contact_time_from_t0_s": contact_time_s,
            "contact_vz_mps": None if first_contact_step is None else round(contact_vz, 6),
            "contact_tilt_deg": None if first_contact_step is None else round(contact_tilt, 4),
            "max_post_contact_tilt_deg": None if first_contact_step is None else round(max_post_tilt, 4),
        }

    ok_vz = contact_vz <= RECOVERY_MAX_VZ_MPS
    ok_contact_tilt = contact_tilt <= RECOVERY_MAX_CONTACT_TILT_DEG
    ok_post_tilt = max_post_tilt < RECOVERY_POST_CONTACT_MAX_TILT_DEG
    success = ok_vz and ok_contact_tilt and ok_post_tilt

    if not ok_vz:
        reason = "impact_vz_exceeded"
    elif not ok_contact_tilt:
        reason = "impact_tilt_exceeded"
    elif not ok_post_tilt:
        reason = "post_contact_tilt_exceeded"
    else:
        reason = "ok"

    return {
        "delay_s": round(delay_s, 6),
        "success": success,
        "reason": reason,
        "contact_time_from_t0_s": contact_time_s,
        "contact_vz_mps": round(contact_vz, 6),
        "contact_tilt_deg": round(contact_tilt, 4),
        "max_post_contact_tilt_deg": round(max_post_tilt, 4),
    }


def run_recovery_sweep(
    plant: plant_mod.QuadPlant,
    safe: safe_descent.SafeDescent,
    snap: np.ndarray,
    fault_u: tuple[float, float, float, float],
    alt: float,
    sweep_step_ms: float = 10.0,
    sweep_max_s: float = 2.0,
    wind_n: float = 0.0,
) -> dict[str, Any]:
    """Sweep takeover delays d = 0, step, ... <= sweep_max_s and compute FTTI."""
    if sweep_step_ms <= 0.0:
        raise ValueError(f"sweep_step_ms must be > 0, got {sweep_step_ms}")
    if sweep_max_s < 0.0:
        raise ValueError(f"sweep_max_s must be >= 0, got {sweep_max_s}")

    step_s = sweep_step_ms / 1000.0
    n_delays = int(math.floor(sweep_max_s / step_s + 1e-9)) + 1
    delays = [round(idx * step_s, 6) for idx in range(n_delays)]

    trials: list[dict[str, Any]] = []
    for d in delays:
        trials.append(_run_recovery_trial(plant, safe, snap, fault_u, d, alt, wind_n=wind_n))

    first_fail_idx: int | None = None
    for idx, tr in enumerate(trials):
        if not tr["success"]:
            first_fail_idx = idx
            break

    if first_fail_idx is None:
        ftti_s: float | None = delays[-1]
        first_failing_d: float | None = None
        non_monotonic = False
    elif first_fail_idx == 0:
        ftti_s = None
        first_failing_d = delays[0]
        non_monotonic = any(tr["success"] for tr in trials[1:])
    else:
        ftti_s = delays[first_fail_idx - 1]
        first_failing_d = delays[first_fail_idx]
        non_monotonic = any(tr["success"] for tr in trials[first_fail_idx + 1 :])

    return {
        "sweep_step_ms": sweep_step_ms,
        "sweep_max_s": sweep_max_s,
        "ftti_s": ftti_s,
        "first_failing_delay_s": first_failing_d,
        "non_monotonic": non_monotonic,
        "trials": trials,
    }


def analyze_ftti(
    modes: Sequence[str] = ALL_MODES,
    alt: float = 1.0,
    sweep_step_ms: float = 10.0,
    sweep_max_s: float = 2.0,
    wind_n: float = 0.0,
    lib_path: Path | None = None,
) -> dict[str, Any]:
    """Run open-loop and recovery-sweep FTTI analysis across `modes`."""
    if alt <= plant_mod.RESTING_HEIGHT:
        raise ValueError(f"alt must exceed resting height ({plant_mod.RESTING_HEIGHT} m), got {alt}")

    plant = plant_mod.QuadPlant()
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if lib_path is None:
        tmp_ctx = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        resolved_lib = hover_c.build_lib(Path(tmp_ctx.name))
    else:
        resolved_lib = lib_path

    try:
        snap, hover_cmd = _snapshot_hover(plant, resolved_lib, alt=alt)
        safe = safe_descent.SafeDescent(resolved_lib, plant.params())

        per_mode: dict[str, Any] = {}
        for mode in modes:
            fault_u = _fault_motors(mode, hover_cmd)
            open_res = run_open_loop(
                plant,
                snap,
                fault_u,
                horizon_s=OPEN_LOOP_HORIZON_S,
                wind_n=wind_n,
            )
            sweep_res = run_recovery_sweep(
                plant=plant,
                safe=safe,
                snap=snap,
                fault_u=fault_u,
                alt=alt,
                sweep_step_ms=sweep_step_ms,
                sweep_max_s=sweep_max_s,
                wind_n=wind_n,
            )
            per_mode[mode] = {
                "fault_motors": [round(val, 6) for val in fault_u],
                "open_loop": open_res,
                "recovery": sweep_res,
            }
    finally:
        plant.clear_wrench()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    return {
        "tool": "ftti.py",
        "label": LABEL,
        "mujoco_version": mujoco.__version__,
        "python_version": platform.python_version(),
        "alt_m": alt,
        "parameters": {
            "timestep_s": plant.dt,
            "settle_s": SETTLE_S,
            "open_loop_horizon_s": OPEN_LOOP_HORIZON_S,
            "sweep_step_ms": sweep_step_ms,
            "sweep_max_s": sweep_max_s,
            "wind_n": float(wind_n),
            "safe_level_s": safe_descent.LEVEL_S,
            "safe_descent_rate_mps": safe_descent.DESCENT_RATE,
            "max_contact_vz_mps": RECOVERY_MAX_VZ_MPS,
            "max_contact_tilt_deg": RECOVERY_MAX_CONTACT_TILT_DEG,
            "post_contact_hold_s": RECOVERY_POST_CONTACT_HOLD_S,
            "post_contact_max_tilt_deg": RECOVERY_POST_CONTACT_MAX_TILT_DEG,
            "settled_hover_cmd": [round(v, 6) for v in hover_cmd],
        },
        "modes": per_mode,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Derive quadrotor Fault-Tolerant Time Interval (FTTI) bounds in MuJoCo."
    )
    parser.add_argument(
        "--modes",
        nargs="+",
        default=list(ALL_MODES),
        help="fault modes to evaluate (cut_all, hold_last, motor0_dead)",
    )
    parser.add_argument("--alt", type=float, default=1.0, help="hover altitude in m (default 1.0)")
    parser.add_argument(
        "--sweep-step-ms",
        type=float,
        default=10.0,
        help="recovery takeover delay step in ms (default 10)",
    )
    parser.add_argument(
        "--sweep-max-s",
        type=float,
        default=2.0,
        help="maximum takeover delay in s (default 2.0)",
    )
    parser.add_argument(
        "--wind-n",
        type=float,
        default=0.0,
        metavar="F",
        help="constant world +x disturbance force in N applied from fault time t0 (default 0.0)",
    )
    parser.add_argument("--json", metavar="PATH", help="also write JSON results to PATH")
    args = parser.parse_args(argv)

    mode_list = _parse_modes(args.modes)
    result = analyze_ftti(
        modes=mode_list,
        alt=float(args.alt),
        sweep_step_ms=float(args.sweep_step_ms),
        sweep_max_s=float(args.sweep_max_s),
        wind_n=float(args.wind_n),
    )
    line = json.dumps(result)
    print(line)
    if args.json:
        out_path = Path(args.json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(line + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
