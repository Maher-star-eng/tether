# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host-side independent safe-descent controller (level, then controlled descent).

Uses its own HoverController instance (separate state from any guest controller).
Contact detection uses MuJoCo 4.0.1's MjData.ncon and MjData.contact[i].geom
(see MuJoCo API Reference: APItypes -> mjContact,
https://mujoco.readthedocs.io/en/stable/APIreference/APItypes.html#mjcontact).
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
from typing import Any

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
for _p in (str(_HERE), str(_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import abi  # noqa: E402
import hover_c  # noqa: E402
import plant as plant_mod  # noqa: E402

LEVEL_S: float = 0.3
DESCENT_RATE: float = 0.4
TARGET_Z: float = plant_mod.RESTING_HEIGHT - 0.05
LANDED_VZ_MAX: float = 0.05
LANDED_TILT_MAX_DEG: float = 30.0
CRASH_TILT_DEG: float = 60.0
LANDED_HOLD_S: float = 0.2
ZERO_MOTORS: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)


def yaw_from_quat(quat: tuple[float, float, float, float]) -> float:
    """Extract heading yaw angle (rad) from world<-body quaternion (w, x, y, z)."""
    qw, qx, qy, qz = quat
    r00 = 1.0 - 2.0 * (qy * qy + qz * qz)
    r10 = 2.0 * (qx * qy + qw * qz)
    return math.atan2(r10, r00)


def quad_floor_contact(plant: plant_mod.QuadPlant) -> bool:
    """Return True if any geom of body 'quad' is in contact with geom 'floor'.

    Inspects MjData.contact[:MjData.ncon] and each mjContact.geom pair (2-element
    geom ID array in MuJoCo 4.0.1; APItypes -> mjContact,
    https://mujoco.readthedocs.io/en/stable/APIreference/APItypes.html#mjcontact).
    """
    ncon = int(plant.data.ncon)
    if ncon <= 0:
        return False
    floor_id = int(plant.model.geom("floor").id)
    quad_body_id = int(plant.model.body("quad").id)
    geom_bodyid = plant.model.geom_bodyid
    contacts = plant.data.contact
    for idx in range(ncon):
        g0 = int(contacts[idx].geom[0])
        g1 = int(contacts[idx].geom[1])
        if g0 == floor_id and int(geom_bodyid[g1]) == quad_body_id:
            return True
        if g1 == floor_id and int(geom_bodyid[g0]) == quad_body_id:
            return True
    return False


class SafeDescent:
    """Independent host safety controller: level for LEVEL_S, then descend and disarm."""

    def __init__(self, lib_path: str | Path, plant_params: dict[str, Any]) -> None:
        self._ctl = hover_c.HoverController(lib_path, plant_params)
        self._engaged: bool = False
        self._landed: bool = False
        self._crashed: bool = False
        self._ground_hold: bool = False
        self._phase: str = "IDLE"
        self._hold_x: float = 0.0
        self._hold_y: float = 0.0
        self._engage_z: float = 0.0
        self._hold_yaw: float = 0.0
        self._elapsed_s: float = 0.0
        self._landed_hold_s: float = 0.0
        self._touchdown: dict[str, Any] | None = None

    @property
    def engaged(self) -> bool:
        return self._engaged

    @property
    def landed(self) -> bool:
        return self._landed

    @property
    def crashed(self) -> bool:
        return self._crashed

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def engage_z(self) -> float:
        return self._engage_z

    @property
    def touchdown(self) -> dict[str, Any] | None:
        return None if self._touchdown is None else dict(self._touchdown)

    def engage(
        self,
        plant_or_state: plant_mod.QuadPlant | abi.State,
        *,
        on_ground: bool = False,
    ) -> None:
        """Reset controller and latch pose; if already in floor contact, keep motors at 0."""
        if isinstance(plant_or_state, plant_mod.QuadPlant):
            state = plant_or_state.state()
            in_contact = quad_floor_contact(plant_or_state) or on_ground
        else:
            state = plant_or_state
            in_contact = on_ground

        self._ctl.reset()
        self._engaged = True
        self._landed = False
        self._crashed = False
        self._ground_hold = in_contact
        self._phase = "GROUND_HOLD" if in_contact else "LEVEL"
        self._hold_x = float(state.pos[0])
        self._hold_y = float(state.pos[1])
        self._engage_z = float(state.pos[2])
        self._hold_yaw = yaw_from_quat(state.quat)
        self._elapsed_s = 0.0
        self._landed_hold_s = 0.0
        self._touchdown = None

    def disengage(self) -> None:
        """Mark safe-descent inactive (e.g. after ESC re-arms to GUEST)."""
        self._engaged = False
        self._ground_hold = False
        self._phase = "IDLE"

    def ref_z(self) -> float:
        """Current vertical reference altitude for the active phase."""
        if self._elapsed_s < LEVEL_S:
            return self._engage_z
        descend_t = self._elapsed_s - LEVEL_S
        if self._engage_z <= TARGET_Z:
            return self._engage_z
        return max(TARGET_Z, self._engage_z - DESCENT_RATE * descend_t)

    def compute_motors(
        self,
        state: abi.State,
        dt: float,
    ) -> tuple[float, float, float, float]:
        """Compute motor commands for the current 1 ms step before plant.step(1)."""
        if not self._engaged or self._landed or self._ground_hold:
            return ZERO_MOTORS
        self._phase = "LEVEL" if self._elapsed_s < LEVEL_S else "DESCEND"
        ref_pos = (self._hold_x, self._hold_y, self.ref_z())
        motors = self._ctl.step(state, ref_pos, self._hold_yaw, dt)
        self._elapsed_s += dt
        return motors

    def observe_post_step(
        self,
        plant: plant_mod.QuadPlant,
        dt: float,
    ) -> tuple[bool, bool]:
        """Inspect contacts and kinematics right after plant.step(1).

        Returns (first_touchdown_this_step, landed).
        """
        if not self._engaged:
            return False, False
        if self._landed:
            return False, True

        in_contact = quad_floor_contact(plant)
        st = plant.state()
        vz_abs = abs(float(st.vel[2]))
        tilt = plant.tilt_deg()
        crash_contact = in_contact and tilt > CRASH_TILT_DEG

        first_touch = False
        if in_contact and self._touchdown is None:
            self._touchdown = {
                "sim_time_s": round(float(plant.data.time), 6),
                "vz_mps": round(vz_abs, 6),
                "tilt_deg": round(tilt, 4),
                "crashed": crash_contact,
            }
            first_touch = True

        if crash_contact:
            assert self._touchdown is not None
            self._touchdown["crashed"] = True
            self._crashed = True
            self._landed = True
            self._phase = "CRASHED"
            return first_touch, True

        if in_contact and vz_abs < LANDED_VZ_MAX and tilt < LANDED_TILT_MAX_DEG:
            self._landed_hold_s += dt
            if self._landed_hold_s + 1e-9 >= LANDED_HOLD_S:
                self._landed = True
                self._phase = "LANDED"
        else:
            self._landed_hold_s = 0.0

        return first_touch, self._landed
