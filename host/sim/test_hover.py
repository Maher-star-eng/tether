# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Closed-loop unittest suite for QuadPlant + C11 hover_ctl.

Skips cleanly if mujoco cannot be imported or no host C compiler is found.
Run: python3 -m unittest discover -s host/sim -p "test_*.py" -v
"""
from __future__ import annotations

from collections.abc import Sequence
import contextlib
import io
import json
import math
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
for _p in (str(_HERE), str(_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import abi  # noqa: E402
import hover_c  # noqa: E402

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]

plant_mod: Any = None
run_hover_mod: Any = None
_CC: str | None = hover_c.find_compiler()
_TMP_DIR: tempfile.TemporaryDirectory[str] | None = None
_LIB_PATH: Path | None = None


def setUpModule() -> None:
    global plant_mod, run_hover_mod, _TMP_DIR, _LIB_PATH
    if mujoco is None:
        raise unittest.SkipTest("mujoco cannot be imported")
    if _CC is None:
        raise unittest.SkipTest("no host C compiler found ($CC, cc, or gcc)")
    import plant as _plant_mod
    import run_hover as _run_hover_mod

    plant_mod = _plant_mod
    run_hover_mod = _run_hover_mod
    _TMP_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    _LIB_PATH = hover_c.build_lib(Path(_TMP_DIR.name), cc=_CC)


def tearDownModule() -> None:
    global _TMP_DIR, _LIB_PATH
    _LIB_PATH = None
    if _TMP_DIR is not None:
        _TMP_DIR.cleanup()
        _TMP_DIR = None


def _pos_err(pos: Sequence[float], ref: Sequence[float]) -> float:
    dx = float(pos[0]) - float(ref[0])
    dy = float(pos[1]) - float(ref[1])
    dz = float(pos[2]) - float(ref[2])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _yaw_err_deg(quat: Sequence[float], ref_yaw: float) -> float:
    qw, qx, qy, qz = float(quat[0]), float(quat[1]), float(quat[2]), float(quat[3])
    r00 = 1.0 - 2.0 * (qy * qy + qz * qz)
    r10 = 2.0 * (qx * qy + qw * qz)
    yaw = math.atan2(r10, r00)
    err = math.atan2(math.sin(ref_yaw - yaw), math.cos(ref_yaw - yaw))
    return abs(math.degrees(err))


class HoverClosedLoopTests(unittest.TestCase):
    def _make_pair(self) -> tuple[Any, hover_c.HoverController]:
        assert _LIB_PATH is not None
        p = plant_mod.QuadPlant()
        self.assertAlmostEqual(p.dt, 0.001, places=9)
        ctl = hover_c.HoverController(_LIB_PATH, p.params())
        return p, ctl

    @staticmethod
    def _settle_hover(
        p: Any,
        ctl: hover_c.HoverController,
        pos: tuple[float, float, float] = (0.0, 0.0, 1.0),
        yaw: float = 0.0,
        steps: int = 1000,
    ) -> None:
        """Settle actuator filter state into steady level hover before a maneuver."""
        p.reset(pos=pos, yaw=yaw)
        ctl.reset()
        dt = p.dt
        for _ in range(steps):
            u = ctl.step(p.state(), pos, yaw, dt)
            p.set_motors(u)
            p.step(1)
        ctl.reset()

    def test_1_unit_level_hover(self) -> None:
        p, ctl = self._make_pair()
        prm = p.params()
        ref = (0.0, 0.0, 1.0)
        st = abi.State(
            sim_time_ns=0,
            pos=ref,
            vel=(0.0, 0.0, 0.0),
            quat=(1.0, 0.0, 0.0, 0.0),
            omega=(0.0, 0.0, 0.0),
        )
        u = ctl.step(st, ref, 0.0, 0.001)
        expected = prm["mass"] * 9.81 / (4.0 * prm["f_max"])
        max_diff = max(abs(val - expected) for val in u)
        spread = max(u) - min(u)
        print(
            f"  [1 unit] u=({u[0]:.4f}, {u[1]:.4f}, {u[2]:.4f}, {u[3]:.4f}) "
            f"expected={expected:.4f} max_diff={max_diff:.2e} spread={spread:.2e}"
        )
        self.assertLess(spread, 1e-6)
        for val in u:
            self.assertLess(abs(val - expected), 1e-3)

        # Verify invalid inputs return -EINVAL (surfaced as ValueError).
        bad_params = dict(prm, mass=-1.0)
        assert _LIB_PATH is not None
        with self.assertRaises(ValueError):
            hover_c.HoverController(_LIB_PATH, bad_params)
        with self.assertRaises(ValueError):
            ctl.step(st, ref, 0.0, 0.0)

    def test_2_takeoff(self) -> None:
        p, ctl = self._make_pair()
        p.reset()  # Resting on the floor at (0, 0, RESTING_HEIGHT).
        ctl.reset()
        ref = (0.0, 0.0, 1.0)
        dt = p.dt

        err_6s = float("inf")
        tilt_6s = float("inf")
        max_err_6_10s = 0.0
        max_tilt = 0.0

        for step_idx in range(1, 10_001):
            u = ctl.step(p.state(), ref, 0.0, dt)
            p.set_motors(u)
            p.step(1)
            err = _pos_err(p.state().pos, ref)
            tilt = p.tilt_deg()
            max_tilt = max(max_tilt, tilt)
            if step_idx == 6_000:
                err_6s = err
                tilt_6s = tilt
            if step_idx >= 6_000:
                max_err_6_10s = max(max_err_6_10s, err)

        final_err = _pos_err(p.state().pos, ref)
        print(
            f"  [2 takeoff] err_6s={err_6s:.4f}m tilt_6s={tilt_6s:.2f}deg "
            f"max_err_6_10s={max_err_6_10s:.4f}m final_err={final_err:.4f}m "
            f"max_tilt={max_tilt:.2f}deg"
        )
        self.assertLess(err_6s, 0.05)
        self.assertLess(tilt_6s, 3.0)
        self.assertLess(max_err_6_10s, 0.05)

    def test_3_step(self) -> None:
        p, ctl = self._make_pair()
        self._settle_hover(p, ctl, pos=(0.0, 0.0, 1.0), yaw=0.0)
        ref = (1.0, -0.5, 1.5)
        dt = p.dt

        max_tilt = 0.0
        for _ in range(8_000):
            u = ctl.step(p.state(), ref, 0.0, dt)
            p.set_motors(u)
            p.step(1)
            max_tilt = max(max_tilt, p.tilt_deg())

        err_8s = _pos_err(p.state().pos, ref)
        final_tilt = p.tilt_deg()
        print(
            f"  [3 step] err_8s={err_8s:.4f}m final_tilt={final_tilt:.2f}deg "
            f"max_tilt={max_tilt:.2f}deg"
        )
        self.assertLess(err_8s, 0.10)
        self.assertLessEqual(max_tilt, 35.0)

    def test_4_disturbance(self) -> None:
        p, ctl = self._make_pair()
        ref = (0.0, 0.0, 1.0)
        self._settle_hover(p, ctl, pos=ref, yaw=0.0)
        dt = p.dt

        max_tilt = 0.0
        peak_err = 0.0

        p.schedule_push((2.0, 0.0, 0.0), duration_s=0.2)
        for _ in range(3_200):
            u = ctl.step(p.state(), ref, 0.0, dt)
            p.set_motors(u)
            p.step(1)
            max_tilt = max(max_tilt, p.tilt_deg())
            peak_err = max(peak_err, _pos_err(p.state().pos, ref))

        err_3s_after = _pos_err(p.state().pos, ref)
        print(
            f"  [4 disturbance] peak_err={peak_err:.4f}m err_3s_after={err_3s_after:.4f}m "
            f"max_tilt={max_tilt:.2f}deg"
        )
        self.assertLess(max_tilt, 30.0)
        self.assertLess(err_3s_after, 0.10)

    def test_5_yaw(self) -> None:
        p, ctl = self._make_pair()
        ref = (0.0, 0.0, 1.0)
        ref_yaw = math.radians(90.0)
        self._settle_hover(p, ctl, pos=ref, yaw=0.0)
        dt = p.dt

        max_pos_err = 0.0
        max_tilt = 0.0
        for _ in range(5_000):
            u = ctl.step(p.state(), ref, ref_yaw, dt)
            p.set_motors(u)
            p.step(1)
            max_pos_err = max(max_pos_err, _pos_err(p.state().pos, ref))
            max_tilt = max(max_tilt, p.tilt_deg())

        st = p.state()
        yaw_err_5s = _yaw_err_deg(st.quat, ref_yaw)
        pos_err_5s = _pos_err(st.pos, ref)
        print(
            f"  [5 yaw] yaw_err_5s={yaw_err_5s:.3f}deg pos_err_5s={pos_err_5s:.4f}m "
            f"max_pos_err={max_pos_err:.4f}m max_tilt={max_tilt:.2f}deg"
        )
        self.assertLess(yaw_err_5s, 5.0)
        self.assertLess(pos_err_5s, 0.10)

    def test_6_run_scenario_headless_push(self) -> None:
        metrics = run_hover_mod.run_scenario(
            seconds=20.0,
            ref_pos=(0.0, 0.0, 1.0),
            yaw_deg=0.0,
            push_n=2.0,
            view=False,
        )
        self.assertIn("mujoco_version", metrics)
        self.assertEqual(metrics["mujoco_version"], mujoco.__version__)
        self.assertEqual(metrics["label"], "MuJoCo sim on host")
        self.assertEqual(metrics["steps"], 20_000)
        self.assertGreater(metrics["max_tilt_deg"], 3.0)
        self.assertLess(metrics["max_tilt_deg"], 30.0)
        self.assertLess(metrics["final_error_m"], 0.05)

        # Also emulate viewer.sync() zeroing data.xfrc_applied every VIEW_SYNC_STRIDE steps
        # to confirm QuadPlant.schedule_push + step() produces the exact same trajectory.
        p_clean, ctl_clean = self._make_pair()
        p_wiped, ctl_wiped = self._make_pair()
        ref = (0.0, 0.0, 1.0)
        self._settle_hover(p_clean, ctl_clean, pos=ref, yaw=0.0)
        self._settle_hover(p_wiped, ctl_wiped, pos=ref, yaw=0.0)
        p_clean.schedule_push((2.0, 0.0, 0.0), duration_s=0.2)
        p_wiped.schedule_push((2.0, 0.0, 0.0), duration_s=0.2)

        tilt_clean = 0.0
        tilt_wiped = 0.0
        for step_idx in range(500):
            u_c = ctl_clean.step(p_clean.state(), ref, 0.0, p_clean.dt)
            p_clean.set_motors(u_c)
            p_clean.step(1)
            tilt_clean = max(tilt_clean, p_clean.tilt_deg())

            u_w = ctl_wiped.step(p_wiped.state(), ref, 0.0, p_wiped.dt)
            p_wiped.set_motors(u_w)
            p_wiped.step(1)
            tilt_wiped = max(tilt_wiped, p_wiped.tilt_deg())
            if step_idx % run_hover_mod.VIEW_SYNC_STRIDE == 0:
                p_wiped.data.xfrc_applied[:] = 0.0

        print(
            f"  [6 run_scenario] max_tilt={metrics['max_tilt_deg']:.2f}deg "
            f"final_err={metrics['final_error_m']:.4f}m "
            f"sync_wipe_tilt_diff={abs(tilt_clean - tilt_wiped):.2e}deg"
        )
        self.assertAlmostEqual(tilt_clean, tilt_wiped, places=9)

    def test_7_cli_main_headless_json(self) -> None:
        assert _TMP_DIR is not None
        out_json = Path(_TMP_DIR.name) / "cli_metrics.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run_hover_mod.main(
                ["--seconds", "8", "--push-n", "0", "--json", str(out_json)]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(out_json.is_file())
        parsed_file = json.loads(out_json.read_text(encoding="utf-8"))
        parsed_stdout = json.loads(buf.getvalue().strip())
        self.assertEqual(parsed_file, parsed_stdout)
        self.assertEqual(parsed_file["label"], "MuJoCo sim on host")
        self.assertIn("mujoco_version", parsed_file)
        self.assertEqual(parsed_file["steps"], 8_000)
        self.assertEqual(parsed_file["pushes"], 0)
        self.assertLess(parsed_file["final_error_m"], 0.05)
        print(
            f"  [7 cli_main] rc={rc} final_err={parsed_file['final_error_m']:.4f}m "
            f"max_err_settled={parsed_file['max_error_after_settling_m']:.4f}m"
        )

    def test_8_push_every_and_start_delay_headless(self) -> None:
        rep = run_hover_mod.run_scenario(
            seconds=12.0,
            ref_pos=(0.0, 0.0, 1.0),
            yaw_deg=0.0,
            push_n=2.0,
            view=False,
            push_every=3.0,
        )
        self.assertGreaterEqual(rep["pushes"], 3)
        self.assertEqual(rep["pushes"], 3)
        self.assertGreater(rep["max_tilt_deg"], 3.0)
        self.assertLess(rep["max_tilt_deg"], 30.0)

        # start_delay applies only in --view mode; headless default metrics are unchanged.
        m_default = run_hover_mod.run_scenario()
        m_no_delay = run_hover_mod.run_scenario(start_delay=0.0)
        m_long_delay = run_hover_mod.run_scenario(start_delay=9.0)
        self.assertEqual(m_default, m_no_delay)
        self.assertEqual(m_default, m_long_delay)
        self.assertEqual(m_default["pushes"], 0)

        # Verify CLI parsing of --push-every, --start-delay, and --exit-when-done.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run_hover_mod.main(
                [
                    "--seconds", "12",
                    "--push-n", "2",
                    "--push-every", "3",
                    "--start-delay", "5",
                    "--exit-when-done",
                ]
            )
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue().strip())
        self.assertEqual(cli_rep["pushes"], rep["pushes"])
        self.assertEqual(cli_rep["max_tilt_deg"], rep["max_tilt_deg"])
        print(
            f"  [8 push_every] pushes={rep['pushes']} max_tilt={rep['max_tilt_deg']:.2f}deg "
            f"headless_delay_invariant={m_default == m_long_delay}"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
