# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Checks of the DEMO-01 pass rules in run_demo_qemu.py with made-up records whose answers are known (no guest, no
simulator, no QEMU). Every clause has a case that passes right at its limit and one that fails just past it.

Run: python3 -m unittest discover -v -s tools/demo -p "test_*.py"
"""
from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_demo_qemu as demo  # noqa: E402

kh = demo.kh
MS = 1_000_000
S = 1_000_000_000
GUEST_OFFSET = 7_000 * S  # guest clock = host clock + this (so a mix-up of the two clocks cannot pass by accident)


def rec(src: str, event: str, t_ms: float, **kw: Any) -> dict[str, Any]:
    """A host-log record read at host time t_ms; guest events carry their own guest stamp."""
    r: dict[str, Any] = {"src": src, "event": event, "t_mono_ns": int(t_ms * MS)}
    if src in ("kicker", "flightctl", "seu-inject"):
        r["t_guest_ns"] = int(t_ms * MS) + GUEST_OFFSET
        r["t_guest_host_ns"] = int(t_ms * MS)
    r.update(kw)
    return r


def mode(t_ms: float, frm: str, to: str, reason: str) -> dict[str, Any]:
    return rec("esc", "MODE", t_ms, **{"from": frm, "to": to, "reason": reason})


def only_fails(tc: unittest.TestCase, checks: dict[str, bool], *names: str) -> None:
    """Exactly these checks are False."""
    tc.assertEqual(sorted(k for k, v in checks.items() if not v), sorted(names))


# ---- trajectory ------------------------------------------------------------------------------------------
def traj(points: list[tuple[float, tuple[float, float, float], float]]) -> dict[str, list[Any]]:
    """(t_ms, position, tilt in degrees about x) -> columns."""
    rows = []
    for t_ms, pos, tilt in points:
        a = math.radians(tilt) / 2.0
        rows.append({"t_mono_ns": int(t_ms * MS), "qpos": [*pos, math.cos(a), math.sin(a), 0.0, 0.0], "mode": "GUEST"})
    return demo.traj_columns(rows)


class Trajectory(unittest.TestCase):
    def test_tilt_from_the_quaternion(self) -> None:
        self.assertAlmostEqual(demo.qpos_tilt_deg([0, 0, 1, 1, 0, 0, 0]), 0.0)
        a = math.radians(30) / 2
        self.assertAlmostEqual(demo.qpos_tilt_deg([0, 0, 1, math.cos(a), math.sin(a), 0, 0]), 30.0)
        self.assertAlmostEqual(demo.qpos_tilt_deg([0, 0, 1, math.cos(a), 0, math.sin(a), 0]), 30.0)
        self.assertAlmostEqual(demo.qpos_tilt_deg([0, 0, 1, math.cos(a), 0, 0, math.sin(a)]), 0.0)  # yaw is not tilt
        self.assertAlmostEqual(demo.qpos_tilt_deg([0, 0, 1, 0, 0, 0, 0]), 0.0)  # a zero quaternion is not an error here

    def test_distance_from_0_0_1(self) -> None:
        self.assertAlmostEqual(demo.qpos_dist([0.0, 0.0, 1.0]), 0.0)
        self.assertAlmostEqual(demo.qpos_dist([0.3, 0.4, 1.0]), 0.5)
        self.assertAlmostEqual(demo.qpos_dist([0.0, 0.0, 0.055]), 0.945)

    def test_traj_at_takes_the_first_sample_at_or_after_the_time(self) -> None:
        tr = traj([(0, (0, 0, 1), 0), (20, (0, 0, 1.1), 0), (40, (0, 0, 1.2), 0)])
        self.assertAlmostEqual(demo.traj_at(tr, 20 * MS)["z_m"], 1.1)
        self.assertAlmostEqual(demo.traj_at(tr, 21 * MS)["z_m"], 1.2)

    def test_traj_at_has_nothing_when_the_trajectory_ended_or_has_a_hole(self) -> None:
        tr = traj([(0, (0, 0, 1), 0), (20, (0, 0, 1), 0), (500, (0, 0, 1), 0)])
        self.assertIsNone(demo.traj_at(tr, 21 * MS + 100 * MS + 1))        # next sample 479 ms away
        self.assertIsNotNone(demo.traj_at(tr, 400 * MS))                    # exactly 100 ms before the sample at 500 ms
        self.assertIsNone(demo.traj_at(tr, 399 * MS))                       # 101 ms before it
        self.assertIsNone(demo.traj_at(tr, 501 * MS))                       # past the end
        self.assertIsNone(demo.traj_at(tr, None))
        self.assertIsNone(demo.traj_at(demo.traj_columns([]), 0))

    def test_first_within_needs_both_distance_and_tilt_and_the_window(self) -> None:
        tr = traj([(0, (0, 0, 0.05), 0), (1000, (0, 0, 1.05), 0), (2000, (0, 0, 1.0), 8.0), (3000, (0, 0, 1.0), 4.9),
                   (4000, (0, 0, 1.1001), 0), (5000, (0, 0, 1.0999), 0)])
        hit = demo.first_within(tr, 0, 6000 * MS, 0.10, 5.0)
        self.assertEqual(hit["t_host_ns"], 1000 * MS)                      # dist 0.05, tilt 0
        self.assertIsNone(demo.first_within(tr, 1500 * MS, 2500 * MS, 0.10, 5.0))   # tilt 8 deg
        self.assertEqual(demo.first_within(tr, 1500 * MS, 6000 * MS, 0.10, 5.0)["t_host_ns"], 3000 * MS)
        self.assertIsNone(demo.first_within(tr, 4000 * MS, 4000 * MS, 0.10, 5.0))   # 0.1001 m is out
        self.assertIsNotNone(demo.first_within(tr, 5000 * MS, 5000 * MS, 0.10, 5.0))  # 0.0999 m is in
        self.assertIsNone(demo.first_within(tr, 6000 * MS, 7000 * MS, 0.10, 5.0))
        self.assertIsNone(demo.first_within(traj([(0, (0, 0, 1), 5.01)]), 0, 0, 0.10, 5.0))   # tilt must be BELOW 5 deg
        self.assertIsNotNone(demo.first_within(traj([(0, (0, 0, 1), 4.99)]), 0, 0, 0.10, 5.0))

    def test_exact_limits_on_the_columns(self) -> None:
        """Distance may be exactly at the limit, tilt must be strictly below it (columns built by hand, no trigonometry)."""
        def cols(dist: float, tilt: float) -> dict[str, list[Any]]:
            return {"t": [0], "dist": [dist], "tilt": [tilt], "z": [1.0], "mode": ["GUEST"]}
        self.assertIsNotNone(demo.first_within(cols(0.10, 4.999), 0, 0, 0.10, 5.0))
        self.assertIsNone(demo.first_within(cols(0.100001, 0.0), 0, 0, 0.10, 5.0))
        self.assertIsNone(demo.first_within(cols(0.0, 5.0), 0, 0, 0.10, 5.0))
        self.assertTrue(demo.pose_check(cols(0.25, 0.0), 0, 0.25, None, "x")[0]["x_position_within_0.25_m_of_0_0_1"])
        self.assertFalse(demo.pose_check(cols(0.250001, 0.0), 0, 0.25, None, "x")[0]["x_position_within_0.25_m_of_0_0_1"])
        self.assertFalse(demo.pose_check(cols(0.0, 5.0), 0, 0.10, 5.0, "x")[0]["x_tilt_below_5_deg"])
        self.assertTrue(demo.pose_check(cols(0.0, 4.999), 0, 0.10, 5.0, "x")[0]["x_tilt_below_5_deg"])

    def test_traj_span_is_inclusive_at_both_ends(self) -> None:
        tr = traj([(0, (0, 0, 1), 0), (10, (0, 0, 1), 0), (20, (0, 0, 1), 0), (30, (0, 0, 1), 0)])
        self.assertEqual(list(demo.traj_span(tr, 10 * MS, 20 * MS)), [1, 2])
        self.assertEqual(list(demo.traj_span(tr, 11 * MS, 19 * MS)), [])
        self.assertEqual(list(demo.traj_span(demo.traj_columns([]), 0, 10)), [])

    def test_pose_check_limits(self) -> None:
        def at(dist: float, tilt: float, limit_tilt: float | None) -> dict[str, bool]:
            tr = traj([(0, (dist, 0, 1), tilt)])
            return demo.pose_check(tr, 0, 0.25, limit_tilt, "x")[0]
        self.assertTrue(all(at(0.2499, 0.0, None).values()))
        self.assertFalse(all(at(0.2501, 0.0, None).values()))
        self.assertEqual(len(at(0.0, 0.0, None)), 1)                        # no tilt limit, no tilt check
        self.assertTrue(all(at(0.0, 4.99, 5.0).values()))
        c = at(0.0, 5.01, 5.0)
        self.assertEqual(sorted(k for k, v in c.items() if not v), ["x_tilt_below_5_deg"])
        self.assertFalse(any(demo.pose_check(demo.traj_columns([]), 0, 0.25, 5.0, "x")[0].values()))
        self.assertFalse(any(demo.pose_check(traj([(0, (0, 0, 1), 0)]), None, 0.25, 5.0, "x")[0].values()))


class EscModeAt(unittest.TestCase):
    def test_last_mode_record_at_or_before_the_time(self) -> None:
        recs = [mode(100, "GUEST", "SAFE", "esc_cmd_stale"), mode(900, "SAFE", "GUEST", "handback_in_air")]
        self.assertEqual(demo.esc_mode_at(recs, 99 * MS), "GUEST")
        self.assertEqual(demo.esc_mode_at(recs, 100 * MS), "SAFE")
        self.assertEqual(demo.esc_mode_at(recs, 899 * MS), "SAFE")
        self.assertEqual(demo.esc_mode_at(recs, 900 * MS), "GUEST")
        self.assertEqual(demo.esc_mode_at([], 5, "DISARMED"), "DISARMED")


# ---- step 1 ----------------------------------------------------------------------------------------------
class Hover(unittest.TestCase):
    T0, T1 = 5000 * MS, 15000 * MS

    def run_events(self, extra: list[dict[str, Any]]) -> dict[str, bool]:
        base = [mode(5000, "DISARMED", "GUEST", "armed_fresh_cmds")]
        return demo.check_hover_events(base + extra, self.T0, self.T1)[0]

    def test_a_quiet_window_passes(self) -> None:
        self.assertEqual(set(self.run_events([]).values()), {True})

    def test_each_listed_kicker_event_fails_it(self) -> None:
        for name in ("HANG", "OVERRUN", "CTL_DIED", "KICKS_WITHHELD"):
            only_fails(self, self.run_events([rec("kicker", name, 9000)]), "no_kicker_HANG_OVERRUN_CTL_DIED_KICKS_WITHHELD")

    def test_a_kicker_event_that_is_not_listed_does_not(self) -> None:
        self.assertEqual(set(self.run_events([rec("kicker", "RECOVERED", 9000)]).values()), {True})

    def test_the_escs_leaving_guest_fails_it(self) -> None:
        only_fails(self, self.run_events([mode(9000, "GUEST", "SAFE", "esc_cmd_stale")]), "ESC_stays_GUEST_for_the_10_s")

    def test_a_qmp_watchdog_fails_it(self) -> None:
        only_fails(self, self.run_events([rec("qmp", "WATCHDOG", 9000)]), "no_QMP_WATCHDOG")

    def test_events_outside_the_window_do_not_count_and_the_end_is_included(self) -> None:
        self.assertEqual(set(self.run_events([rec("kicker", "HANG", 4999)]).values()), {True})
        self.assertEqual(set(self.run_events([rec("kicker", "HANG", 15001)]).values()), {True})
        only_fails(self, self.run_events([rec("kicker", "HANG", 15000)]), "no_kicker_HANG_OVERRUN_CTL_DIED_KICKS_WITHHELD")
        only_fails(self, self.run_events([rec("kicker", "HANG", 5000)]), "no_kicker_HANG_OVERRUN_CTL_DIED_KICKS_WITHHELD")


# ---- steps 2 and 3 ---------------------------------------------------------------------------------------
def crash_records(t0: float = 10_000, died: float = 150, start: float = 160, recovered: float = 280, tier: int = 1,
                  new_pid: int = 222, with_start: bool = True, with_rec: bool = True) -> list[dict[str, Any]]:
    out = [rec("flightctl", "FAULT_RX", t0, fault_id=101), rec("flightctl", "FAULT_CRASH", t0 + 1, fault_id=101, tier=1),
           rec("kicker", "CTL_DIED", t0 + died, tier=tier)]
    if with_start:
        out.append(rec("flightctl", "START", t0 + died + (start - died), pid=new_pid))
    if with_rec:
        out.append(rec("kicker", "RECOVERED", t0 + recovered))
    return out


class Crash(unittest.TestCase):
    OLD = 111

    def run_crash(self, recs: list[dict[str, Any]], before: list[dict[str, Any]] | None = None) -> dict[str, bool]:
        before = [mode(1000, "DISARMED", "GUEST", "armed_fresh_cmds")] if before is None else before
        f = kh.follow(recs, 101, "crash")
        return demo.check_demo_crash(f, self.OLD, recs, before)[0]

    def test_a_clean_crash_passes(self) -> None:
        self.assertEqual(set(self.run_crash(crash_records()).values()), {True})

    def test_ctl_died_must_be_tier_1(self) -> None:
        only_fails(self, self.run_crash(crash_records(tier=2)), "kicker_CTL_DIED_tier_1")

    def test_the_new_start_needs_a_new_pid(self) -> None:
        only_fails(self, self.run_crash(crash_records(new_pid=self.OLD)), "new_START_with_a_new_pid")
        only_fails(self, self.run_crash(crash_records(with_start=False)), "new_START_with_a_new_pid",
                   "new_START_within_2_s_of_CTL_DIED_guest")

    def test_the_new_start_within_2_s_of_ctl_died_by_the_guest_clock(self) -> None:
        self.assertEqual(set(self.run_crash(crash_records(died=100, start=2100, recovered=2200)).values()), {True})
        only_fails(self, self.run_crash(crash_records(died=100, start=2101, recovered=2200)),
                   "new_START_within_2_s_of_CTL_DIED_guest")

    def test_a_missing_recovered_fails(self) -> None:
        only_fails(self, self.run_crash(crash_records(with_rec=False)), "kicker_RECOVERED")

    def test_the_esc_must_be_in_guest_5_s_after_the_injection(self) -> None:
        gone = [mode(10_200, "GUEST", "SAFE", "esc_cmd_stale")]
        only_fails(self, self.run_crash(crash_records() + gone), "ESC_in_GUEST_5_s_after_the_injection_host")
        back_in_time = gone + [mode(14_999, "SAFE", "GUEST", "handback_in_air")]
        self.assertEqual(set(self.run_crash(crash_records() + back_in_time).values()), {True})
        too_late = gone + [mode(15_001, "SAFE", "GUEST", "handback_in_air")]
        only_fails(self, self.run_crash(crash_records() + too_late), "ESC_in_GUEST_5_s_after_the_injection_host")

    def test_an_esc_that_was_already_safe_before_the_window_is_not_in_guest(self) -> None:
        before = [mode(1000, "DISARMED", "GUEST", "armed_fresh_cmds"), mode(9000, "GUEST", "SAFE", "esc_cmd_stale")]
        only_fails(self, self.run_crash(crash_records(), before), "ESC_in_GUEST_5_s_after_the_injection_host")

    def test_a_qmp_watchdog_in_the_window_fails(self) -> None:
        only_fails(self, self.run_crash(crash_records() + [rec("qmp", "WATCHDOG", 18_000)]), "no_QMP_WATCHDOG")

    def test_no_fault_rx_fails_the_rx_dependent_checks(self) -> None:
        recs = [r for r in crash_records() if r["event"] != "FAULT_RX"]
        c = self.run_crash(recs)
        self.assertFalse(c["kicker_CTL_DIED_tier_1"])
        self.assertFalse(c["ESC_in_GUEST_5_s_after_the_injection_host"])


def hang_records(t0: float = 20_000, hang_reason: str = "esc_cmd_stale", kill_to_start: float = 100,
                 back_after_cleared: float = 200, tier: int = 2, kill_ok: bool = True, with_cleared: bool = True,
                 with_back: bool = True, new_pid: int = 333) -> list[dict[str, Any]]:
    kill_t = t0 + 330
    out = [rec("flightctl", "FAULT_RX", t0, fault_id=102), rec("flightctl", "FAULT_HANG", t0 + 1, fault_id=102, tier=2),
           mode(t0 + 310, "GUEST", "SAFE", hang_reason),
           rec("kicker", "HANG", t0 + 320, tier=tier, beat_age_ms=312), rec("kicker", "SAFE_REQ_SET", t0 + 321, ok=True),
           rec("kicker", "CTL_KILL_REQ", kill_t, ok=kill_ok),
           rec("flightctl", "START", kill_t + kill_to_start, pid=new_pid), rec("kicker", "RECOVERED", kill_t + 500)]
    if with_cleared:
        out.append(rec("kicker", "SAFE_REQ_CLEARED", kill_t + 501, ok=True))
        if with_back:
            out.append(mode(kill_t + 501 + back_after_cleared, "SAFE", "GUEST", "handback_in_air"))
    return out


class Hang(unittest.TestCase):
    OLD = 111

    def run_hang(self, recs: list[dict[str, Any]]) -> dict[str, bool]:
        return demo.check_demo_hang(kh.follow(recs, 102, "hang"), self.OLD, recs)[0]

    def test_a_clean_hang_passes_with_either_esc_reason(self) -> None:
        for reason in ("esc_cmd_stale", "guest_safe_state_req"):
            self.assertEqual(set(self.run_hang(hang_records(hang_reason=reason)).values()), {True})

    def test_any_other_esc_reason_fails(self) -> None:
        only_fails(self, self.run_hang(hang_records(hang_reason="qmp_watchdog")),
                   "ESC_SAFE_reason_guest_safe_state_req_or_esc_cmd_stale")

    def test_the_hang_must_be_tier_2(self) -> None:
        only_fails(self, self.run_hang(hang_records(tier=3)), "kicker_HANG_tier_2")

    def test_the_kill_must_be_ok(self) -> None:
        only_fails(self, self.run_hang(hang_records(kill_ok=False)), "kill_CTL_KILL_REQ_ok")

    def test_the_new_start_within_2_s_of_the_kill_by_the_guest_clock(self) -> None:
        self.assertEqual(set(self.run_hang(hang_records(kill_to_start=2000)).values()), {True})
        only_fails(self, self.run_hang(hang_records(kill_to_start=2001)), "new_START_within_2_s_of_the_kill_guest")

    def test_the_new_start_needs_a_new_pid(self) -> None:
        only_fails(self, self.run_hang(hang_records(new_pid=self.OLD)), "new_START_with_a_new_pid")

    def test_the_esc_must_be_back_within_5_s_of_safe_req_cleared(self) -> None:
        self.assertEqual(set(self.run_hang(hang_records(back_after_cleared=5000)).values()), {True})
        only_fails(self, self.run_hang(hang_records(back_after_cleared=5001)), "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host")
        only_fails(self, self.run_hang(hang_records(with_back=False)), "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host")

    def test_an_esc_return_before_safe_req_cleared_is_not_within_the_limit(self) -> None:
        only_fails(self, self.run_hang(hang_records(back_after_cleared=-5)), "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host")

    def test_a_missing_safe_req_cleared_fails_it_and_the_return(self) -> None:
        only_fails(self, self.run_hang(hang_records(with_cleared=False)), "SAFE_REQ_CLEARED",
                   "ESC_back_in_GUEST_within_5_s_of_SAFE_REQ_CLEARED_host")

    def test_a_qmp_watchdog_fails(self) -> None:
        only_fails(self, self.run_hang(hang_records() + [rec("qmp", "WATCHDOG", 29_000)]), "no_QMP_WATCHDOG")


class TenSecondsLater(unittest.TestCase):
    def test_from_the_escs_return_when_it_left_guest(self) -> None:
        recs = hang_records()
        f = kh.follow(recs, 102, "hang")
        self.assertEqual(demo.back_in_guest_ns(f), f["esc_back"]["t_mono_ns"])

    def test_from_the_injection_when_it_never_left_guest(self) -> None:
        recs = crash_records()
        f = kh.follow(recs, 101, "crash")
        self.assertEqual(demo.back_in_guest_ns(f), 10_000 * MS)

    def test_none_when_it_left_and_never_came_back(self) -> None:
        recs = hang_records(with_back=False)
        self.assertIsNone(demo.back_in_guest_ns(kh.follow(recs, 102, "hang")))


# ---- step 4 ----------------------------------------------------------------------------------------------
def stall_records(wd_ms: float = 967.0, safe_after_wd: float | None = 0.1, entry: bool = False, begin_id: int = 103,
                  with_begin: bool = True, with_reset: bool = True, reset_before: bool = False, t_cmd: float = 30_000,
                  stale_first: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if with_begin:
        out.append(rec("seu-inject", "STALL_BEGIN", t_cmd + 10, fault_id=begin_id, tier=3))
    if reset_before:
        out.append(rec("qmp", "RESET", t_cmd + 100))
    if stale_first and not entry:
        out.append(mode(t_cmd + 310, "GUEST", "SAFE", "esc_cmd_stale"))
    wd_t = t_cmd + wd_ms
    out.append(rec("qmp", "WATCHDOG", wd_t))
    if safe_after_wd is not None:
        if entry:
            out.append(mode(wd_t + safe_after_wd, "GUEST", "SAFE", "qmp_watchdog"))
        else:
            out.append(rec("esc", "SAFE_UPGRADED", wd_t + safe_after_wd, from_reason="esc_cmd_stale", reason="qmp_watchdog"))
    if with_reset:
        out.append(rec("qmp", "RESET", wd_t + 9))
    return out


class Stall(unittest.TestCase):
    T_CMD = 30_000 * MS

    def run_stall(self, **kw: Any) -> dict[str, bool]:
        return demo.check_demo_stall(stall_records(**kw), self.T_CMD, 103)[0]

    def test_the_observed_sequence_passes(self) -> None:
        self.assertEqual(set(self.run_stall().values()), {True})

    def test_a_safe_entry_with_reason_qmp_watchdog_passes_too(self) -> None:
        self.assertEqual(set(self.run_stall(entry=True, stale_first=False).values()), {True})

    def test_the_bite_window_0_8_to_1_5_s_after_the_command(self) -> None:
        key = "QMP_WATCHDOG_0_8_to_1_5_s_after_the_stall_command_host"
        for ok_ms in (800.0, 1000.0, 1500.0):
            self.assertEqual(set(self.run_stall(wd_ms=ok_ms).values()), {True}, ok_ms)
        for bad_ms in (799.9, 1500.1, 100.0, 3000.0):
            only_fails(self, self.run_stall(wd_ms=bad_ms), key)

    def test_the_esc_record_within_300_ms_of_the_event(self) -> None:
        key = "ESC_SAFE_reason_qmp_watchdog_by_entry_or_upgrade_0_to_300_ms_after_the_event_host"
        self.assertEqual(set(self.run_stall(safe_after_wd=300.0).values()), {True})
        only_fails(self, self.run_stall(safe_after_wd=300.1), key)
        only_fails(self, self.run_stall(safe_after_wd=-0.1, stale_first=True), key)

    def test_without_an_upgrade_the_reason_stays_esc_cmd_stale_and_it_fails(self) -> None:
        only_fails(self, self.run_stall(safe_after_wd=None),
                   "ESC_SAFE_reason_qmp_watchdog_by_entry_or_upgrade_0_to_300_ms_after_the_event_host")

    def test_stall_begin_must_be_seen_with_the_right_id(self) -> None:
        only_fails(self, self.run_stall(with_begin=False), "STALL_BEGIN_seen_at_the_host_before_the_WATCHDOG")
        only_fails(self, self.run_stall(begin_id=104), "STALL_BEGIN_seen_at_the_host_before_the_WATCHDOG")

    def test_a_reset_must_follow_the_watchdog(self) -> None:
        only_fails(self, self.run_stall(with_reset=False), "QMP_RESET_follows_the_WATCHDOG")
        only_fails(self, self.run_stall(with_reset=False, reset_before=True), "QMP_RESET_follows_the_WATCHDOG")

    def test_no_watchdog_at_all_fails_every_check_that_needs_it(self) -> None:
        recs = [r for r in stall_records() if r["event"] != "WATCHDOG"]
        c = demo.check_demo_stall(recs, self.T_CMD, 103)[0]
        self.assertFalse(any(c.values()))

    def test_the_numbers_it_reports_name_their_clock(self) -> None:
        _, info = demo.check_demo_stall(stall_records(), self.T_CMD, 103)
        self.assertAlmostEqual(info["stall_command_to_QMP_WATCHDOG_ms_host"], 967.0)
        self.assertAlmostEqual(info["STALL_BEGIN_to_QMP_WATCHDOG_ms_guest_to_host_via_sync"], 957.0)
        self.assertAlmostEqual(info["stall_command_to_first_ESC_SAFE_ms_host"], 310.0)
        self.assertEqual(info["first_ESC_SAFE_reason"], "esc_cmd_stale")
        self.assertEqual(info["qmp_watchdog_reason_came_by"], "upgrade")
        self.assertEqual(demo.check_demo_stall(stall_records(entry=True, stale_first=False), self.T_CMD, 103)[1]
                         ["qmp_watchdog_reason_came_by"], "entry")


# ---- step 5 ----------------------------------------------------------------------------------------------
def descent_records(land_after_wd: float = 3300.0, reason: str = "safe_descent_landed", unsafe: int = 0,
                    unsafe_event: bool = False, hand_back: bool = False, with_stats: bool = True,
                    with_land: bool = True) -> list[dict[str, Any]]:
    wd_t = 30_967.0
    out = [mode(30_310, "GUEST", "SAFE", "esc_cmd_stale"), rec("qmp", "WATCHDOG", wd_t)]
    if with_stats:
        out += [rec("sim-bridge", "STATS", 30_000, unsafe_cmds=0, mode="GUEST"),
                rec("sim-bridge", "STATS", wd_t + 2000, unsafe_cmds=unsafe, mode="SAFE")]
    if unsafe_event:
        out.append(rec("esc", "UNSAFE_CMD", wd_t + 1000))
    if hand_back:
        out.append(mode(wd_t + 500, "SAFE", "GUEST", "handback_in_air"))
    out.append(rec("safe-descent", "TOUCHDOWN", wd_t + land_after_wd - 200, vz_mps=0.14, tilt_deg=0.0))
    if with_land:
        out.append(mode(wd_t + land_after_wd, "SAFE", "LANDED", reason))
    return out


class Descent(unittest.TestCase):
    def run_descent(self, **kw: Any) -> dict[str, bool]:
        recs = descent_records(**kw)
        return demo.check_demo_descent(recs, kh.first(kh.evs(recs, "qmp", "WATCHDOG")))[0]

    def test_the_observed_descent_passes(self) -> None:
        self.assertEqual(set(self.run_descent().values()), {True})

    def test_landed_within_30_s_of_the_bite(self) -> None:
        self.assertEqual(set(self.run_descent(land_after_wd=30_000.0).values()), {True})
        only_fails(self, self.run_descent(land_after_wd=30_000.1), "ESC_LANDED_within_30_s_of_the_bite_host")
        c = self.run_descent(with_land=False)
        self.assertFalse(c["ESC_LANDED_within_30_s_of_the_bite_host"])
        self.assertFalse(c["ESC_LANDED_reason_safe_descent_landed"])

    def test_the_landed_reason_must_be_safe_descent_landed(self) -> None:
        only_fails(self, self.run_descent(reason="touchdown_confirmed"), "ESC_LANDED_reason_safe_descent_landed")

    def test_unsafe_cmds_must_stay_0(self) -> None:
        only_fails(self, self.run_descent(unsafe=1), "unsafe_cmds_stays_0")
        only_fails(self, self.run_descent(unsafe_event=True), "unsafe_cmds_stays_0")
        only_fails(self, self.run_descent(with_stats=False), "unsafe_cmds_stays_0")

    def test_a_hand_back_before_landed_fails(self) -> None:
        only_fails(self, self.run_descent(hand_back=True), "no_hand_back_in_the_air")

    def test_the_rearm_after_landed_is_not_a_hand_back(self) -> None:
        recs = descent_records() + [mode(70_000, "LANDED", "GUEST", "rearmed_fresh_cmds")]
        self.assertEqual(set(demo.check_demo_descent(recs, kh.first(kh.evs(recs, "qmp", "WATCHDOG")))[0].values()), {True})


# ---- step 6 ----------------------------------------------------------------------------------------------
def boot2_records(**over: Any) -> list[dict[str, Any]]:
    p: dict[str, Any] = {"cause": "WATCHDOG", "raw": 0x1200, "init_ok": True, "armed_ok": True, "armed": 1, "ham_ok": True,
                         "hello": True}
    p.update(over)
    return [rec("kicker", "BOOT_CAUSE", 100, cause=p["cause"], raw=p["raw"]), rec("kicker", "SAFE_REQ_INIT", 101, ok=p["init_ok"]),
            rec("flightctl", "HAM_SETUP", 800, ok=p["ham_ok"]), rec("flightctl", "KICKER_CONNECTED", 801, hello=p["hello"]),
            rec("kicker", "WDT_ARMED", 802, ok=p["armed_ok"], armed=p["armed"])]


class Boot2(unittest.TestCase):
    def test_the_observed_second_boot_passes(self) -> None:
        self.assertEqual(set(demo.check_demo_boot2(boot2_records(), True)[0].values()), {True})

    def test_each_clause_fails_alone(self) -> None:
        for over, key in ((dict(cause="NORMAL", raw=0), "kicker_BOOT_CAUSE_WATCHDOG_raw_0x1200"),
                          (dict(raw=0x1000), "kicker_BOOT_CAUSE_WATCHDOG_raw_0x1200"),
                          (dict(init_ok=False), "kicker_SAFE_REQ_INIT_ok"),
                          (dict(armed_ok=False), "kicker_WDT_ARMED_ok_armed_1"),
                          (dict(armed=0), "kicker_WDT_ARMED_ok_armed_1"),
                          (dict(ham_ok=False), "flightctl_HAM_SETUP_ok"),
                          (dict(hello=False), "flightctl_KICKER_CONNECTED_hello_true")):
            only_fails(self, demo.check_demo_boot2(boot2_records(**over), True)[0], key)

    def test_a_guest_that_did_not_boot_fails(self) -> None:
        only_fails(self, demo.check_demo_boot2(boot2_records(), False)[0], "the_guest_booted_again_after_the_reset")

    def test_missing_records_fail_their_checks(self) -> None:
        c = demo.check_demo_boot2([], True)[0]
        self.assertEqual(sorted(k for k, v in c.items() if v), ["the_guest_booted_again_after_the_reset"])


class Banner(unittest.TestCase):
    FIRST_BOOT = [rec("kicker", "BOOT_CAUSE", 100, cause="NORMAL", raw=0, sim_time_ns=1)]
    BITE = [rec("qmp", "WATCHDOG", 30_000, sim_time_ns=2, data={"action": "reset"})]
    SECOND_BOOT = [rec("kicker", "BOOT_CAUSE", 60_000, cause="WATCHDOG", raw=0x1200, sim_time_ns=3)]

    def test_the_banner_shows_watchdog_after_the_second_boot(self) -> None:
        c, info = demo.check_banner(self.FIRST_BOOT + self.BITE + self.SECOND_BOOT)
        self.assertEqual(set(c.values()), {True})
        self.assertEqual(info["dashboard_reset_banner"]["after_the_QMP_WATCHDOG"]["kind"], "WATCHDOG")
        self.assertFalse(info["dashboard_reset_banner"]["after_the_QMP_WATCHDOG"]["host_emulation"])
        self.assertEqual(info["dashboard_reset_banner"]["final"]["kind"], "BOOT_CAUSE")

    def test_without_the_second_boot_cause_it_does_not(self) -> None:
        self.assertFalse(any(demo.check_banner(self.FIRST_BOOT + self.BITE)[0].values()))

    def test_a_normal_boot_cause_last_does_not_show_watchdog(self) -> None:
        normal = [rec("kicker", "BOOT_CAUSE", 60_000, cause="NORMAL", raw=0, sim_time_ns=3)]
        self.assertFalse(any(demo.check_banner(self.FIRST_BOOT + self.BITE + normal)[0].values()))

    def test_only_a_boot_cause_record_can_make_the_banner_pass(self) -> None:
        # a QMP WATCHDOG record that happens to carry a cause in its data is still kind WATCHDOG, not the guest's own word
        odd = [rec("qmp", "WATCHDOG", 60_000, sim_time_ns=3, data={"cause": "WATCHDOG"})]
        self.assertFalse(any(demo.check_banner(self.FIRST_BOOT + odd)[0].values()))

    def test_an_empty_log_has_no_banner(self) -> None:
        self.assertFalse(any(demo.check_banner([])[0].values()))


# ---- step 7 ----------------------------------------------------------------------------------------------
class Resume(unittest.TestCase):
    def test_the_rearm_on_the_ground(self) -> None:
        arm = mode(60_000, "LANDED", "GUEST", "rearmed_fresh_cmds")
        self.assertEqual(set(demo.check_demo_resume(arm).values()), {True})

    def test_other_reasons_or_origins_or_nothing_fail(self) -> None:
        self.assertFalse(any(demo.check_demo_resume(mode(1, "DISARMED", "GUEST", "armed_fresh_cmds")).values()))
        self.assertFalse(any(demo.check_demo_resume(mode(1, "SAFE", "GUEST", "handback_in_air")).values()))
        self.assertFalse(any(demo.check_demo_resume(mode(1, "LANDED", "GUEST", "armed_fresh_cmds")).values()))
        self.assertFalse(any(demo.check_demo_resume({}).values()))

    def test_back_within_20_s_of_the_rearm_uses_samples_in_the_window_only(self) -> None:
        t0 = 60_000
        tr = traj([(t0, (0, 0, 0.055), 0), (t0 + 10_000, (0, 0, 0.5), 0), (t0 + 20_000, (0, 0, 1.0), 0),
                   (t0 + 20_001, (0, 0, 1.0), 0)])
        self.assertEqual(demo.first_within(tr, t0 * MS, (t0 + 20_000) * MS, 0.10, 5.0)["t_host_ns"], (t0 + 20_000) * MS)
        tr2 = traj([(t0, (0, 0, 0.055), 0), (t0 + 20_001, (0, 0, 1.0), 0)])
        self.assertIsNone(demo.first_within(tr2, t0 * MS, (t0 + 20_000) * MS, 0.10, 5.0))


# ---- bookkeeping -----------------------------------------------------------------------------------------
class Settle(unittest.TestCase):
    def make(self) -> Any:
        r = object.__new__(demo.Demo)
        r.steps, r.pending = {}, {}
        return r

    def test_a_deferred_check_that_fails_fails_the_step(self) -> None:
        r = self.make()
        r.pending["1"] = {"checks": {"a": True}, "keys": [], "outputs": {}, "extra": {},
                          "deferred": [lambda ctx: ({"b": False}, {"x": 1})]}
        r.settle({})
        self.assertEqual(r.steps["1"]["result"], "fail")
        self.assertEqual(r.steps["1"]["checks"], {"a": True, "b": False})
        self.assertEqual(r.steps["1"]["measured_after_the_run"], {"x": 1})

    def test_all_true_passes_and_a_step_never_staged_is_not_run(self) -> None:
        r = self.make()
        r.pending["1"] = {"checks": {"a": True}, "keys": [], "outputs": {}, "extra": {},
                          "deferred": [lambda ctx: ({"b": True}, {})]}
        r.settle({})
        self.assertEqual(r.steps["1"]["result"], "pass")
        self.assertEqual({n: r.steps[n]["result"] for n in demo.ORDER[1:]}, {n: "not run" for n in demo.ORDER[1:]})

    def test_a_step_with_no_checks_cannot_pass(self) -> None:
        r = self.make()
        r.pending["1"] = {"checks": {}, "keys": [], "outputs": {}, "extra": {}, "deferred": []}
        r.settle({})
        self.assertEqual(r.steps["1"]["result"], "fail")

    def test_a_step_that_was_skipped_is_kept_as_it_is(self) -> None:
        r = self.make()
        r.skip("5", demo.STEP_TITLES["5"], "step 4 did not end in a bite")
        r.settle({})
        self.assertEqual(r.steps["5"]["why"], "step 4 did not end in a bite")


class Paths(unittest.TestCase):
    def test_the_next_free_result_name_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            self.assertEqual(demo.next_result_path(p).name, "demo-qemu-1.json")
            (p / "demo-qemu-1.json").write_text("{}")
            (p / "demo-qemu-3.json").write_text("{}")
            self.assertEqual(demo.next_result_path(p).name, "demo-qemu-2.json")
            (p / "demo-qemu-2.json").write_text("{}")
            self.assertEqual(demo.next_result_path(p).name, "demo-qemu-4.json")


class RulesAsWritten(unittest.TestCase):
    """The constants are the numbers of DEMO-01's table; if the table changes, this fails and the runner is checked."""

    def test_the_numbers_are_in_the_decision_record(self) -> None:
        text = (demo.REPO / "docs" / "decisions.md").read_text(encoding="utf-8")
        block = text[text.index("**DEMO-01"):]
        block = block[:block.index("**KH-01a")]
        for needle in ("0.10 m", "0.25 m", "within 2 s", "within 5 s", "10 s later", "0.8–1.5 s", "300 ms", "within 30 s",
                       "< 20°", "within 20 s", "< 5°", "0x1200", "seu-inject stall -d 3000"):
            self.assertIn(needle, block, needle)
        self.assertEqual((demo.HOVER_DIST_M, demo.RECOVER_DIST_M, demo.HOVER_TILT_DEG, demo.DESCENT_TILT_MAX_DEG),
                         (0.10, 0.25, 5.0, 20.0))
        self.assertEqual((demo.BITE_WINDOW_MS, demo.ESC_AFTER_WATCHDOG_MS, demo.LANDED_WITHIN_S, demo.RESUME_WITHIN_S,
                          demo.AFTER_FAULT_S, demo.STALL_DURATION_MS, demo.RAW_BOOT_CAUSE_WATCHDOG),
                         ((800.0, 1500.0), 300.0, 30.0, 20.0, 10.0, 3000, 0x1200))


if __name__ == "__main__":
    unittest.main()
