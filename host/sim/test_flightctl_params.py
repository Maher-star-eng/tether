# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Check that FC_PLANT_* #defines in apps/flightctl/flightctl_core.h match QuadPlant().params().

Skips cleanly when mujoco is not installed, like the other host/sim tests.
"""
from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_CORE_HEADER = _REPO / "apps" / "flightctl" / "flightctl_core.h"

if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]

_DEFINE_RE = re.compile(
    r"^\s*#define\s+(FC_PLANT_[A-Z0-9_]+)\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$"
)

_EXPECTED_MAP: dict[str, str] = {
    "FC_PLANT_MASS": "mass",
    "FC_PLANT_JXX": "jxx",
    "FC_PLANT_JYY": "jyy",
    "FC_PLANT_JZZ": "jzz",
    "FC_PLANT_ARM": "arm",
    "FC_PLANT_K_YAW": "k_yaw",
    "FC_PLANT_F_MAX": "f_max",
}


def setUpModule() -> None:
    if mujoco is None:
        raise unittest.SkipTest("mujoco cannot be imported")


def _parse_fc_plant_defines(path: Path) -> dict[str, float]:
    defines: dict[str, float] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _DEFINE_RE.match(line)
        if m:
            defines[m.group(1)] = float(m.group(2))
    return defines


class FlightctlParamsTest(unittest.TestCase):
    def test_fc_plant_defines_match_quadplant(self) -> None:
        import plant

        self.assertTrue(_CORE_HEADER.is_file(), f"missing header: {_CORE_HEADER}")
        defines = _parse_fc_plant_defines(_CORE_HEADER)
        params = plant.QuadPlant().params()

        for macro, key in _EXPECTED_MAP.items():
            self.assertIn(macro, defines, f"missing #define {macro} in {_CORE_HEADER}")
            self.assertLessEqual(
                abs(defines[macro] - float(params[key])),
                1e-12,
                f"{macro}={defines[macro]!r} differs from QuadPlant().params()[{key!r}]={params[key]!r}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
