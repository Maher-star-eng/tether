# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Tests for tools/ftti/ftti.py open-loop excursions and safe-descent recovery sweep.

Skips cleanly if mujoco cannot be imported or no host C compiler is found.
Run: python3 -m unittest discover -s tools/ftti -p "test_*.py" -v
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
_SIM_DIR = _REPO / "host" / "sim"
for _p in (str(_HERE), str(_SIM_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import hover_c  # noqa: E402

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]

ftti_mod: Any = None
_CC: str | None = hover_c.find_compiler()
_TMP_DIR: tempfile.TemporaryDirectory[str] | None = None
_LIB_PATH: Path | None = None


def setUpModule() -> None:
    global ftti_mod, _TMP_DIR, _LIB_PATH
    if mujoco is None:
        raise unittest.SkipTest("mujoco cannot be imported")
    if _CC is None:
        raise unittest.SkipTest("no host C compiler found ($CC, cc, or gcc)")
    import ftti as _ftti_mod

    ftti_mod = _ftti_mod
    _TMP_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    _LIB_PATH = hover_c.build_lib(Path(_TMP_DIR.name), cc=_CC)


def tearDownModule() -> None:
    global _TMP_DIR, _LIB_PATH
    _LIB_PATH = None
    if _TMP_DIR is not None:
        _TMP_DIR.cleanup()
        _TMP_DIR = None


class FttiAnalysisTests(unittest.TestCase):
    def test_open_loop_and_recovery_sweep(self) -> None:
        assert _LIB_PATH is not None
        res = ftti_mod.analyze_ftti(
            modes=("cut_all", "hold_last", "motor0_dead"),
            alt=1.0,
            sweep_step_ms=50.0,
            sweep_max_s=0.6,
            lib_path=_LIB_PATH,
        )
        self.assertEqual(
            res["label"],
            "MuJoCo sim on host (physics only; no QEMU/QNX timing)",
        )
        self.assertEqual(res["mujoco_version"], mujoco.__version__)

        cut = res["modes"]["cut_all"]
        hold = res["modes"]["hold_last"]
        m0 = res["modes"]["motor0_dead"]

        # 1. cut_all open-loop first contact in [0.40, 0.55] s with |vz| in [3.5, 5.0] m/s.
        cut_contact = cut["open_loop"]["first_contact"]
        self.assertIsNotNone(cut_contact)
        assert cut_contact is not None
        self.assertGreaterEqual(cut_contact["time_s"], 0.40)
        self.assertLessEqual(cut_contact["time_s"], 0.55)
        self.assertGreaterEqual(cut_contact["vz_mps"], 3.5)
        self.assertLessEqual(cut_contact["vz_mps"], 5.0)

        # 2. motor0_dead reaches tilt > 30 deg in < 1.0 s.
        m0_t30 = m0["open_loop"]["time_to_tilt_deg_s"]["30"]
        self.assertIsNotNone(m0_t30)
        assert m0_t30 is not None
        self.assertLess(m0_t30, 1.0)

        # 3. hold_last reaches tilt > 30 deg later than cut_all's contact time (or never).
        hold_t30 = hold["open_loop"]["time_to_tilt_deg_s"]["30"]
        if hold_t30 is not None:
            self.assertGreater(hold_t30, cut_contact["time_s"])

        # 4. Recovery sweep (step 50 ms, max 0.6 s): cut_all succeeds at d = 0, fails at 0.6 s,
        #    and FTTI(cut_all) is strictly in (0, 0.45) s.
        cut_rec = cut["recovery"]
        trials_by_d = {round(t["delay_s"], 3): t for t in cut_rec["trials"]}
        self.assertTrue(trials_by_d[0.0]["success"])
        self.assertFalse(trials_by_d[0.6]["success"])
        ftti_cut = cut_rec["ftti_s"]
        self.assertIsNotNone(ftti_cut)
        assert ftti_cut is not None
        self.assertGreater(ftti_cut, 0.0)
        self.assertLess(ftti_cut, 0.45)

        print(
            f"  [ftti] cut_all contact={cut_contact['time_s']:.3f}s "
            f"|vz|={cut_contact['vz_mps']:.2f}m/s FTTI={ftti_cut:.3f}s; "
            f"motor0_dead t30={m0_t30:.3f}s; hold_last t30={hold_t30}"
        )

        # With wind = 0, hold_last does not drift 0.5 m within 10 s.
        self.assertIsNone(hold["open_loop"]["time_to_horiz_drift_m_s"]["0.5"])

    def test_wind_disturbance_hold_last_drift_and_cut_all_d0_recovery(self) -> None:
        assert _LIB_PATH is not None
        res_wind = ftti_mod.analyze_ftti(
            modes=("cut_all", "hold_last"),
            alt=1.0,
            sweep_step_ms=200.0,
            sweep_max_s=0.2,
            wind_n=1.0,
            lib_path=_LIB_PATH,
        )
        self.assertEqual(res_wind["parameters"]["wind_n"], 1.0)

        drift_05 = res_wind["modes"]["hold_last"]["open_loop"]["time_to_horiz_drift_m_s"]["0.5"]
        self.assertIsNotNone(drift_05)
        assert drift_05 is not None
        self.assertLessEqual(drift_05, 3.0)

        cut_trials = res_wind["modes"]["cut_all"]["recovery"]["trials"]
        self.assertEqual(cut_trials[0]["delay_s"], 0.0)
        self.assertTrue(cut_trials[0]["success"])
        print(
            f"  [ftti wind=1N] hold_last drift_0.5m={drift_05:.3f}s "
            f"cut_all_d0_ok={cut_trials[0]['success']}"
        )

    def test_cli_writes_json(self) -> None:
        assert _TMP_DIR is not None
        out_json = Path(_TMP_DIR.name) / "ftti_cli.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ftti_mod.main(
                [
                    "--modes", "cut_all",
                    "--alt", "1.0",
                    "--sweep-step-ms", "200",
                    "--sweep-max-s", "0.6",
                    "--json", str(out_json),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(out_json.is_file())
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertIn("cut_all", parsed["modes"])
        self.assertEqual(parsed["label"], ftti_mod.LABEL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
