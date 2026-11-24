# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""ctypes binding and shared-library build helper for apps/flightctl/hover_ctl.c."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import ctypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_BRIDGE_DIR = str(_HERE.parents[0] / "bridge")
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)
import abi  # noqa: E402

HOVER_CTL_DIR: Path = _REPO / "apps" / "flightctl"
HOVER_CTL_SRC: Path = HOVER_CTL_DIR / "hover_ctl.c"

CFLAGS_BASE: tuple[str, ...] = (
    "-std=c11",
    "-O2",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-Wconversion",
)


def find_compiler(cc: str | None = None) -> str | None:
    """Resolve the host C compiler ($CC, then cc, then gcc), or None if absent."""
    candidates = [cc] if cc else [os.environ.get("CC"), "cc", "gcc"]
    for cand in candidates:
        if not cand:
            continue
        resolved = shutil.which(cand)
        if resolved is not None:
            return resolved
        if Path(cand).is_file():
            return cand
    return None


def build_lib(out_dir: Path, cc: str | None = None) -> Path:
    """Compile apps/flightctl/hover_ctl.c into a shared library in out_dir."""
    compiler = find_compiler(cc)
    if compiler is None:
        raise RuntimeError("no host C compiler found (checked $CC, cc, gcc)")

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    lib_name = "hover_ctl.dll" if os.name == "nt" else "libhover_ctl.so"
    lib_path = out_path / lib_name

    cmd: list[str] = [compiler, *CFLAGS_BASE, "-shared"]
    if os.name != "nt":
        cmd.append("-fPIC")
    cmd.extend([f"-I{HOVER_CTL_DIR}", "-o", str(lib_path), str(HOVER_CTL_SRC)])
    if os.name != "nt":
        cmd.append("-lm")

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"failed to compile hover_ctl.c with {' '.join(cmd)}:\n{exc.stderr}"
        ) from exc
    return lib_path


class HoverParams(ctypes.Structure):
    """Exact mirror of struct hover_params in apps/flightctl/hover_ctl.h."""

    _fields_ = [
        ("mass", ctypes.c_double),
        ("g", ctypes.c_double),
        ("jxx", ctypes.c_double),
        ("jyy", ctypes.c_double),
        ("jzz", ctypes.c_double),
        ("arm", ctypes.c_double),
        ("k_yaw", ctypes.c_double),
        ("f_max", ctypes.c_double),
        ("kp_pos", ctypes.c_double * 3),
        ("kd_pos", ctypes.c_double * 3),
        ("ki_pos", ctypes.c_double * 3),
        ("i_limit", ctypes.c_double),
        ("k_att", ctypes.c_double * 3),
        ("k_rate", ctypes.c_double * 3),
        ("tilt_max_rad", ctypes.c_double),
    ]


class HoverState(ctypes.Structure):
    """Exact mirror of struct hover_state in apps/flightctl/hover_ctl.h."""

    _fields_ = [
        ("pos", ctypes.c_double * 3),
        ("vel", ctypes.c_double * 3),
        ("quat", ctypes.c_double * 4),
        ("omega", ctypes.c_double * 3),
    ]


class HoverRef(ctypes.Structure):
    """Exact mirror of struct hover_ref in apps/flightctl/hover_ctl.h."""

    _fields_ = [
        ("pos", ctypes.c_double * 3),
        ("yaw", ctypes.c_double),
    ]


class HoverCtl(ctypes.Structure):
    """Exact mirror of struct hover_ctl in apps/flightctl/hover_ctl.h."""

    _fields_ = [
        ("p", HoverParams),
        ("integ", ctypes.c_double * 3),
    ]


_MotorOutArray = ctypes.c_float * 4


class HoverController:
    """Python wrapper around the compiled C11 hover controller."""

    def __init__(self, lib_path: str | Path, params: Mapping[str, Any]) -> None:
        self._lib = ctypes.CDLL(str(lib_path))

        self._lib.hover_init.argtypes = [ctypes.POINTER(HoverCtl), ctypes.POINTER(HoverParams)]
        self._lib.hover_init.restype = ctypes.c_int

        self._lib.hover_reset.argtypes = [ctypes.POINTER(HoverCtl)]
        self._lib.hover_reset.restype = None

        self._lib.hover_default_params.argtypes = [
            ctypes.POINTER(HoverParams),
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
            ctypes.c_double,
        ]
        self._lib.hover_default_params.restype = None

        self._lib.hover_step.argtypes = [
            ctypes.POINTER(HoverCtl),
            ctypes.POINTER(HoverState),
            ctypes.POINTER(HoverRef),
            ctypes.c_double,
            _MotorOutArray,
        ]
        self._lib.hover_step.restype = ctypes.c_int

        if "jxx" in params and "jyy" in params and "jzz" in params:
            jxx = float(params["jxx"])
            jyy = float(params["jyy"])
            jzz = float(params["jzz"])
        else:
            inertia = params["inertia"]
            jxx, jyy, jzz = float(inertia[0]), float(inertia[1]), float(inertia[2])

        self.params = HoverParams()
        self._lib.hover_default_params(
            ctypes.byref(self.params),
            float(params["mass"]),
            jxx,
            jyy,
            jzz,
            float(params["arm"]),
            float(params["k_yaw"]),
            float(params["f_max"]),
        )

        self._ctl = HoverCtl()
        rc = int(self._lib.hover_init(ctypes.byref(self._ctl), ctypes.byref(self.params)))
        if rc != 0:
            raise ValueError(f"hover_init failed with rc={rc}")

    def reset(self) -> None:
        """Clear controller integrator state."""
        self._lib.hover_reset(ctypes.byref(self._ctl))

    def step(
        self,
        state: abi.State,
        ref_pos: Sequence[float],
        ref_yaw: float,
        dt: float,
    ) -> tuple[float, float, float, float]:
        """Run one controller step and return the 4 normalized motor commands."""
        if len(ref_pos) != 3:
            raise ValueError(f"ref_pos must have 3 elements, got {len(ref_pos)}")

        c_state = HoverState()
        c_state.pos[0], c_state.pos[1], c_state.pos[2] = (
            float(state.pos[0]),
            float(state.pos[1]),
            float(state.pos[2]),
        )
        c_state.vel[0], c_state.vel[1], c_state.vel[2] = (
            float(state.vel[0]),
            float(state.vel[1]),
            float(state.vel[2]),
        )
        c_state.quat[0], c_state.quat[1], c_state.quat[2], c_state.quat[3] = (
            float(state.quat[0]),
            float(state.quat[1]),
            float(state.quat[2]),
            float(state.quat[3]),
        )
        c_state.omega[0], c_state.omega[1], c_state.omega[2] = (
            float(state.omega[0]),
            float(state.omega[1]),
            float(state.omega[2]),
        )

        c_ref = HoverRef()
        c_ref.pos[0], c_ref.pos[1], c_ref.pos[2] = (
            float(ref_pos[0]),
            float(ref_pos[1]),
            float(ref_pos[2]),
        )
        c_ref.yaw = float(ref_yaw)

        out = _MotorOutArray()
        rc = int(
            self._lib.hover_step(
                ctypes.byref(self._ctl),
                ctypes.byref(c_state),
                ctypes.byref(c_ref),
                float(dt),
                out,
            )
        )
        if rc != 0:
            raise ValueError(f"hover_step failed with rc={rc}")
        return (float(out[0]), float(out[1]), float(out[2]), float(out[3]))
