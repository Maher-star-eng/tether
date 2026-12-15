# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host unit tests for tools/linkguard/run_linkguard_qemu.py pure check rules (LINKGUARD-01)."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import run_linkguard_qemu as lg  # noqa: E402


def _quat_roll(deg: float) -> list[float]:
    half = 0.5 * math.radians(deg)
    return [math.cos(half), math.sin(half), 0.0, 0.0]


class LinkGuardRunnerRuleTests(unittest.TestCase):
    def test_traj_window_metrics_and_tilt(self) -> None:
        rows = [
            {"sim_time_ns": 100, "qpos": [0.0, 0.0, 1.0, *_quat_roll(0.0)]},
            {"sim_time_ns": 500, "qpos": [0.1, 0.0, 0.96, *_quat_roll(12.5)]},
            {"sim_time_ns": 1000, "qpos": [0.02, -0.01, 0.99, *_quat_roll(1.5)]},
            {"sim_time_ns": 2000, "qpos": [0.9, 0.0, 0.2, *_quat_roll(40.0)]},
        ]
        m = lg.compute_traj_window_metrics(rows, 200, 1200)
        self.assertEqual(m["samples"], 2)
        self.assertAlmostEqual(m["z_min"], 0.96, places=4)
        self.assertAlmostEqual(m["z_sag_max_m"], 0.04, places=4)
        self.assertAlmostEqual(m["max_tilt_deg"], 12.5, places=2)
        self.assertLess(m["final_dist_to_ref_m"], 0.03)

        empty = lg.compute_traj_window_metrics(rows, 5000, 6000)
        self.assertEqual(empty["samples"], 0)
        self.assertIsNone(empty["z_min"])

    def test_scenario_1_calm_crash_pass_and_fail_edges(self) -> None:
        fc_lp = {"ok": True, "io_errno": 1, "wdt_errno": 13}
        k_lp = {"ok": True, "io_errno": 1}
        resumed = {"stale_ms": 14}
        st_b = {"mode": "GUEST", "safe_entries": 0, "max_stale_ms": 6.0}
        st_a = {"mode": "GUEST", "safe_entries": 0, "max_stale_ms": 18.0}
        hdr_b = {"boot_nonce": 0xBEEF, "same_boot_restarts": 0}
        hdr_a = {"boot_nonce": 0xBEEF, "same_boot_restarts": 1}

        chk = lg.check_scenario_1_calm_crash(
            fc_lp, k_lp, 100, 200, 300, 300, resumed, st_b, st_a, [], [], hdr_b, hdr_a
        )
        self.assertTrue(all(chk.values()), chk)

        bad_stale = lg.check_scenario_1_calm_crash(
            fc_lp, k_lp, 100, 200, 300, 300, {"stale_ms": 50}, st_b, st_a, [], [], hdr_b, hdr_a
        )
        self.assertFalse(bad_stale["flightctl_data_resumed_stale_lt_50ms"])

        bad_fc_restart = lg.check_scenario_1_calm_crash(
            fc_lp, k_lp, 100, 200, 300, 301, resumed, st_b, st_a, [], [], hdr_b, hdr_a
        )
        self.assertFalse(bad_fc_restart["flightctl_did_not_restart"])

    def test_scenario_2_crosswind_crash_pass_and_fail_edges(self) -> None:
        wind = {"force": [2.0, 0.0, 0.0], "duration_s": 3.0}
        st = {"mode": "GUEST", "safe_entries": 0, "max_stale_ms": 22.0}
        traj = {"samples": 50, "z_min": 0.94, "max_tilt_deg": 14.7, "final_dist_to_ref_m": 0.04}
        chk = lg.check_scenario_2_crosswind_crash(
            wind, 200, 210, 300, 300, {"stale_ms": 18}, st, st, [], [], traj
        )
        self.assertTrue(all(chk.values()), chk)

        sag_fail = lg.check_scenario_2_crosswind_crash(
            wind, 200, 210, 300, 300, {"stale_ms": 18}, st, st, [], [], dict(traj, z_min=0.89)
        )
        self.assertFalse(sag_fail["post_crash_z_min_ge_0_90m"])

        tilt_fail = lg.check_scenario_2_crosswind_crash(
            wind, 200, 210, 300, 300, {"stale_ms": 18}, st, st, [], [], dict(traj, max_tilt_deg=20.1)
        )
        self.assertFalse(tilt_fail["post_crash_max_tilt_lt_20deg"])

    def test_scenario_3_kicker_hot_heal_pass_and_fail_edges(self) -> None:
        chk = lg.check_scenario_3_kicker_hot_heal(
            400,
            400,
            {"tier": 2},
            {"ok": True, "errno": 0},
            {"ok": True},
            {"pid": 302},
            300,
            {"recovery_ms": 140},
            {"ok": True, "errno": 0},
            {"to": "GUEST", "reason": "handback_in_air"},
            {"handbacks": 0, "mode": "GUEST"},
            {"handbacks": 1, "mode": "GUEST"},
            [],
        )
        self.assertTrue(all(chk.values()), chk)

        bad_set = lg.check_scenario_3_kicker_hot_heal(
            400,
            400,
            {"tier": 2},
            {"ok": False, "errno": 9},
            {"ok": True},
            {"pid": 302},
            300,
            {"recovery_ms": 140},
            {"ok": True, "errno": 0},
            {"to": "GUEST", "reason": "handback_in_air"},
            {"handbacks": 0, "mode": "GUEST"},
            {"handbacks": 1, "mode": "GUEST"},
            [],
        )
        self.assertFalse(bad_set["safe_req_set_ok_errno_0"])

    def test_scenario_4_sigterm_detach_pass_and_fail_edges(self) -> None:
        chk = lg.check_scenario_4_sigterm_detach(500, True, [], False)
        self.assertTrue(all(chk.values()), chk)

        respawn_fail = lg.check_scenario_4_sigterm_detach(500, True, [501], True)
        self.assertFalse(respawn_fail["zero_devp_processes_500ms_after_sigterm"])
        self.assertFalse(respawn_fail["dev_tether0_removed_after_sigterm"])

    def test_scenario_5_subtick_ab_pass_and_fail_edges(self) -> None:
        std = {
            "rate_hz": 499.8,
            "missed_share": 0.0005,
            "echo_p50_ns": 2_010_000,
            "echo_p99_ns": 2_890_000,
            "driver_ticks": 17_000,
            "driver_tick_late_max_ns": 1_200_000,
        }
        sub = {
            "rate_hz": 499.9,
            "missed_share": 0.0003,
            "echo_p50_ns": 1_510_000,
            "echo_p99_ns": 2_210_000,
            "driver_ticks": 34_000,
            "driver_tick_late_max_ns": 950_000,
        }
        chk = lg.check_scenario_5_subtick_ab(std, sub)
        self.assertTrue(all(chk.values()), chk)

        bad_ratio = lg.check_scenario_5_subtick_ab(std, dict(sub, driver_ticks=25_000))
        self.assertFalse(bad_ratio["subtick_ticks_ge_1_8x_std"])

        bad_rate = lg.check_scenario_5_subtick_ab(std, dict(sub, rate_hz=494.0))
        self.assertFalse(bad_rate["subtick_gate01_rate_ge_495hz"])


if __name__ == "__main__":
    unittest.main()
