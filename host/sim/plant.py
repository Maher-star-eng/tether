# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""MuJoCo quadrotor plant wrapper for host-side simulation and HIL testing."""
from __future__ import annotations

from collections.abc import Sequence
import math
from pathlib import Path
import sys
from typing import Any

import mujoco
import numpy as np

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = str(_HERE.parents[0] / "bridge")
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)
import abi  # noqa: E402

DEFAULT_XML: Path = _HERE / "quad.xml"
RESTING_HEIGHT: float = 0.055


class QuadPlant:
    """Thin wrapper around the MuJoCo 1 kHz quadrotor model (host/sim/quad.xml)."""

    def __init__(self, xml_path: str | Path = DEFAULT_XML) -> None:
        self.xml_path = Path(xml_path)
        self.model = mujoco.MjModel.from_xml_path(str(self.xml_path))
        self.data = mujoco.MjData(self.model)
        self.reset()

    @property
    def dt(self) -> float:
        return float(self.model.opt.timestep)

    def reset(
        self,
        pos: Sequence[float] = (0.0, 0.0, RESTING_HEIGHT),
        yaw: float = 0.0,
    ) -> None:
        """Reset state, place the quadrotor at (pos, yaw), and run mj_forward."""
        if len(pos) != 3:
            raise ValueError(f"pos must have 3 elements, got {len(pos)}")
        mujoco.mj_resetData(self.model, self.data)
        qpos = self.data.joint("root").qpos
        qpos[0] = float(pos[0])
        qpos[1] = float(pos[1])
        qpos[2] = float(pos[2])
        half_yaw = 0.5 * float(yaw)
        qpos[3] = math.cos(half_yaw)
        qpos[4] = 0.0
        qpos[5] = 0.0
        qpos[6] = math.sin(half_yaw)
        mujoco.mj_forward(self.model, self.data)

    def set_motors(self, u: Sequence[float]) -> None:
        """Clip normalized motor commands to [0, 1] and write into data.ctrl."""
        if len(u) != 4:
            raise ValueError(f"expected 4 motor commands, got {len(u)}")
        np.clip(np.asarray(u, dtype=np.float64), 0.0, 1.0, out=self.data.ctrl)

    def step(self, n: int = 1) -> None:
        """Advance the physics simulation by n timesteps."""
        if n < 0:
            raise ValueError(f"step count n must be >= 0, got {n}")
        if n > 0:
            mujoco.mj_step(self.model, self.data, nstep=n)

    def state(self) -> abi.State:
        """Return current plant state in the bridge ABI format.

        Frame conventions confirmed in the official MuJoCo documentation
        ("Overview -> Floating objects", doc/overview.rst,
        https://mujoco.readthedocs.io/en/stable/overview.html#floating-objects):
          - free-joint qpos[0:3] is 3D position in the world (global) frame;
          - free-joint qpos[3:7] is unit quaternion (w, x, y, z) world<-body;
          - free-joint qvel[0:3] is 3D linear velocity in the world (global) frame;
          - free-joint qvel[3:6] is 3D angular velocity in the local (body) frame.
        """
        root = self.data.joint("root")
        qpos = root.qpos
        qvel = root.qvel
        return abi.State(
            sim_time_ns=self.time_ns(),
            pos=(float(qpos[0]), float(qpos[1]), float(qpos[2])),
            vel=(float(qvel[0]), float(qvel[1]), float(qvel[2])),
            quat=(float(qpos[3]), float(qpos[4]), float(qpos[5]), float(qpos[6])),
            omega=(float(qvel[3]), float(qvel[4]), float(qvel[5])),
        )

    def time_ns(self) -> int:
        """Simulation time in integer nanoseconds."""
        return int(round(float(self.data.time) * 1_000_000_000.0))

    def params(self) -> dict[str, Any]:
        """Read physical quadrotor parameters directly from the compiled MjModel."""
        quad = self.model.body("quad")
        iquat = quad.iquat
        iquat_aligned = (
            abs(abs(float(iquat[0])) - 1.0) < 1e-6
            and float(np.linalg.norm(iquat[1:4])) < 1e-6
        )
        assert iquat_aligned, (
            f"quad inertial frame must be aligned with body frame, got body_iquat={iquat}"
        )

        mass = float(quad.subtreemass[0])
        jxx = float(quad.inertia[0])
        jyy = float(quad.inertia[1])
        jzz = float(quad.inertia[2])

        expected_signs = ((1.0, -1.0, -1.0), (1.0, 1.0, 1.0), (-1.0, 1.0, -1.0), (-1.0, -1.0, 1.0))
        arms: list[float] = []
        k_yaws: list[float] = []
        f_maxs: list[float] = []

        for idx, (sx, sy, sc) in enumerate(expected_signs):
            spos = self.model.site(f"rotor{idx}").pos
            dx = float(spos[0]) * sx
            dy = float(spos[1]) * sy
            assert dx > 0.0 and abs(dx - dy) < 1e-6, (
                f"rotor{idx} site pos {spos} does not match symmetric (+/-d, +/-d) layout"
            )
            arms.append(dx)

            act = self.model.actuator(f"motor{idx}")
            fz_gear = float(act.gear[2])
            tz_gear = float(act.gear[5])
            gain = float(act.gainprm[0])
            assert fz_gear > 0.0 and gain > 0.0, f"motor{idx} invalid thrust gain/gear"
            assert tz_gear * sc > 0.0, f"motor{idx} yaw gear {tz_gear} has unexpected sign"
            f_maxs.append(gain * fz_gear)
            k_yaws.append(abs(tz_gear) / fz_gear)

        arm = arms[0]
        k_yaw = k_yaws[0]
        f_max = f_maxs[0]
        assert all(abs(a - arm) < 1e-6 for a in arms), f"inconsistent rotor arm offsets: {arms}"
        assert all(abs(k - k_yaw) < 1e-6 for k in k_yaws), f"inconsistent rotor k_yaw: {k_yaws}"
        assert all(abs(f - f_max) < 1e-6 for f in f_maxs), f"inconsistent rotor f_max: {f_maxs}"

        return {
            "mass": mass,
            "inertia": (jxx, jyy, jzz),
            "jxx": jxx,
            "jyy": jyy,
            "jzz": jzz,
            "arm": arm,
            "k_yaw": k_yaw,
            "f_max": f_max,
        }

    def apply_wrench(
        self,
        force: Sequence[float] = (0.0, 0.0, 0.0),
        torque: Sequence[float] = (0.0, 0.0, 0.0),
    ) -> None:
        """Apply an external world-frame force (N) and torque (N*m) at the quadrotor CoM."""
        if len(force) != 3 or len(torque) != 3:
            raise ValueError("force and torque must each have 3 elements")
        wrench = self.data.body("quad").xfrc_applied
        wrench[0] = float(force[0])
        wrench[1] = float(force[1])
        wrench[2] = float(force[2])
        wrench[3] = float(torque[0])
        wrench[4] = float(torque[1])
        wrench[5] = float(torque[2])

    def clear_wrench(self) -> None:
        """Clear any external wrench on the quadrotor body."""
        self.data.body("quad").xfrc_applied[:] = 0.0

    def tilt_deg(self) -> float:
        """Angle in degrees between the quadrotor body +z axis and world +z."""
        qpos = self.data.joint("root").qpos
        qw, qx, qy, qz = float(qpos[3]), float(qpos[4]), float(qpos[5]), float(qpos[6])
        norm2 = qw * qw + qx * qx + qy * qy + qz * qz
        if norm2 <= 0.0:
            return 0.0
        cos_tilt = 1.0 - 2.0 * (qx * qx + qy * qy) / norm2
        cos_tilt = max(-1.0, min(1.0, cos_tilt))
        return math.degrees(math.acos(cos_tilt))
