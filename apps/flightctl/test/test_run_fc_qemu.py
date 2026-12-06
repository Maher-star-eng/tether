# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Checks of the FC-02a frame rule, the PAUSE-01 gap labels and the fault windows in run_fc_qemu.py, with made-up
traces whose answers are known (no guest, no simulator).

Run: python3 -m unittest apps/flightctl/test/test_run_fc_qemu.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_fc_qemu as fcq  # noqa: E402
from test_analyze_missed_frames import MS, make_trace  # noqa: E402

N = 2000  # rows; arming at row 20, so 1980 steps and 990 frames after it


def commands(late_at: tuple[int, ...] = (), lost_at: tuple[int, ...] = ()) -> dict[int, int]:
    """One command per frame f, read at row 2f. A frame in late_at is answered 2 rows late and the next frame 1 row
    late (a 4-row gap, so one step with a command 3 ms old); a frame in lost_at is never answered."""
    fresh: dict[int, int] = {}
    for f in range(N // 2):
        if f in lost_at:
            continue
        row = 2 * f + (2 if f in late_at else 1 if (f - 1) in late_at else 0)
        fresh[row] = f
    return fresh


def measures(fresh: dict[int, int]) -> dict:
    return fcq.step4_frame_measures(*make_trace(N, fresh))


def checks_for(frames: dict) -> dict[str, bool]:
    summary = {"steps": 1980, "final_pos": [0.0, 0.0, 1.0], "final_tilt_deg": 0.1, "esc_mode": "GUEST",
               "unsafe_cmds": 0, "safe_entries": 0, "missed_frames": 7, "evring_bad_json": 0, "evring_resyncs": 0}
    checks, _ = fcq.check_step4(summary, {"t_mono_ns": 0}, {"t_mono_ns": 10**9, "sim_time_ns": 20 * MS,
                                                             "reason": "armed_fresh_cmds"},
                                {"budget_blown_windows": 0, "events_dropped": 0}, frames)
    return checks


NEVER = "frames_never_answered_at_most_1_percent_of_the_frames_after_arming"
LATE3 = "host_steps_with_a_command_3_ms_old_or_more_at_most_1_percent_of_the_steps_after_arming"
OLD = "missed_frames_at_most_1_percent_of_steps_after_arming"


class FrameRule(unittest.TestCase):
    def test_clean_trace_passes_both(self) -> None:
        m = measures(commands())
        self.assertEqual(m["frames_never_answered"]["never_answered"], 0)
        self.assertEqual(m["steps_with_a_command_3_ms_old_or_more"]["steps"], 0)
        c = checks_for(m)
        self.assertTrue(c[NEVER] and c[LATE3])

    def test_the_old_missed_frames_check_is_gone(self) -> None:
        self.assertNotIn(OLD, checks_for(measures(commands())))

    def test_late_commands_fail_only_the_3_ms_rule(self) -> None:
        # 25 late answers, spaced 20 frames apart: each makes one step with a command 3 ms old (1.26 % of 1980)
        late = tuple(range(40, 40 + 25 * 20, 20))
        m = measures(commands(late_at=late))
        self.assertEqual(m["frames_never_answered"]["never_answered"], 0)
        self.assertEqual(m["steps_with_a_command_3_ms_old_or_more"]["steps"], 25)
        c = checks_for(m)
        self.assertTrue(c[NEVER])
        self.assertFalse(c[LATE3])

    def test_just_under_1_percent_of_late_commands_passes(self) -> None:
        late = tuple(range(40, 40 + 19 * 20, 20))  # 19 steps = 0.96 % of 1980
        m = measures(commands(late_at=late))
        self.assertEqual(m["steps_with_a_command_3_ms_old_or_more"]["steps"], 19)
        self.assertTrue(checks_for(m)[LATE3])

    def test_lost_frames_fail_the_never_answered_rule(self) -> None:
        lost = tuple(range(40, 40 + 12 * 20, 20))  # 12 of 990 frames = 1.2 %
        m = measures(commands(lost_at=lost))
        self.assertEqual(m["frames_never_answered"]["never_answered"], 12)
        self.assertFalse(checks_for(m)[NEVER])

    def test_just_under_1_percent_of_lost_frames_passes(self) -> None:
        lost = tuple(range(40, 40 + 9 * 20, 20))  # 9 of 990 frames = 0.91 %
        m = measures(commands(lost_at=lost))
        self.assertEqual(m["frames_never_answered"]["never_answered"], 9)
        self.assertTrue(checks_for(m)[NEVER])

    def test_the_escs_2_ms_count_is_reported_without_a_limit(self) -> None:
        late = tuple(range(40, 40 + 100 * 8, 8))  # a lot of late commands: 2 ms count is large, never a check
        m = measures(commands(late_at=late))
        reported = m["esc_missed_frames_at_least_2_ms_reported_no_limit"]
        self.assertGreater(reported["missed"], 0)
        self.assertNotIn("esc_missed_frames_at_least_2_ms_reported_no_limit", checks_for(m))
        self.assertFalse(any("missed_frames" in k for k in checks_for(m)))

    def test_no_trace_means_both_frame_checks_fail(self) -> None:
        c = checks_for({})
        self.assertFalse(c[NEVER])
        self.assertFalse(c[LATE3])
        c = checks_for({"error": "the ESC never reached GUEST in this trace"})
        self.assertFalse(c[NEVER] or c[LATE3])

    def test_an_esc_that_never_armed_is_an_error_not_a_pass(self) -> None:
        meta, cols = make_trace(200, {i: i // 2 for i in range(0, 200, 2)}, arm=10**6)
        self.assertIn("error", fcq.step4_frame_measures(meta, cols))


class Gaps(unittest.TestCase):
    def trace(self, gap_rows: range) -> dict[str, list[int]]:
        fresh = {i: i // 2 for i in range(0, 400, 2) if i not in gap_rows}
        return make_trace(400, fresh)[1]

    def test_a_gap_of_5_steps_or_more_is_listed_and_shorter_ones_are_not(self) -> None:
        cols = self.trace(range(200, 208, 2))  # 4 commands missing: a gap of 10 steps (rows 198 -> 208)
        gaps = fcq.command_gaps(cols, [])
        self.assertEqual([g["gap_steps"] for g in gaps], [10])
        cols = self.trace(range(200, 204, 2))  # 2 commands missing: a gap of 6 steps
        self.assertEqual([g["gap_steps"] for g in fcq.command_gaps(cols, [])], [6])
        cols = self.trace(range(200, 202, 2))  # 1 command missing: a gap of 4 steps, not listed
        self.assertEqual(fcq.command_gaps(cols, []), [])

    def test_a_gap_of_exactly_5_steps_is_listed_and_4_is_not(self) -> None:
        def with_gap(rows_between: int) -> dict[str, list[int]]:
            rows = list(range(0, 200, 2)) + [198 + rows_between + 2 * k for k in range(50)]
            return make_trace(400, {r: k for k, r in enumerate(rows)})[1]

        self.assertEqual([g["gap_steps"] for g in fcq.command_gaps(with_gap(5), [])], [5])
        self.assertEqual(fcq.command_gaps(with_gap(4), []), [])

    def test_label_is_guest_pause_without_a_fault_window(self) -> None:
        cols = self.trace(range(200, 208, 2))
        g = fcq.command_gaps(cols, [])[0]
        self.assertEqual(g["label"], "guest_pause")
        self.assertIsNone(g["cause"])
        self.assertEqual(g["gap_ms_host"], 10.0)
        self.assertEqual(g["guest_gap_ms_guest_clock"], 10.0)

    def test_label_is_fault_gap_when_a_fault_window_overlaps(self) -> None:
        cols = self.trace(range(200, 208, 2))
        t = cols["t_host_start_ns"]
        inside = (t[203], t[204], "fault 7")
        before = (t[100], t[150], "fault 8")
        after = (t[300], t[310], "fault 9")
        g = fcq.command_gaps(cols, [before, inside, after])[0]
        self.assertEqual(g["label"], "fault_gap")
        self.assertEqual(g["cause"], ["fault 7"])
        for w in (before, after):
            self.assertEqual(fcq.command_gaps(cols, [w])[0]["label"], "guest_pause")

    def test_a_window_that_starts_before_the_gap_and_ends_inside_it_counts(self) -> None:
        cols = self.trace(range(200, 208, 2))
        t = cols["t_host_start_ns"]
        self.assertEqual(fcq.command_gaps(cols, [(t[190], t[200], "x")])[0]["label"], "fault_gap")

    def test_host_step_stalls_need_more_than_100_ms(self) -> None:
        fresh = {i: i // 2 for i in range(0, 400, 2)}
        cols = make_trace(400, fresh, host_ns={i: 10**12 + i * MS + (150 * MS if i >= 300 else 0) for i in range(400)})[1]
        stalls = fcq.host_step_stalls(cols)
        self.assertEqual(len(stalls), 1)
        self.assertEqual(stalls[0]["gap_ms"], 151.0)
        cols = make_trace(400, fresh, host_ns={i: 10**12 + i * MS + (99 * MS if i >= 300 else 0) for i in range(400)})[1]
        self.assertEqual(fcq.host_step_stalls(cols), [])


class Windows(unittest.TestCase):
    @staticmethod
    def rec(event: str, t: int, **kw) -> dict:
        return {"src": "flightctl", "event": event, "t_mono_ns": t, **kw}

    def test_a_restart_closes_the_window_one_second_after_START(self) -> None:
        recs = [self.rec("START", 1 * 10**9), self.rec("FAULT_RX", 5 * 10**9, fault_id=30),
                self.rec("START", 8 * 10**9)]
        (lo, hi, cause), = fcq.fault_windows(recs)
        self.assertEqual((lo, hi), (5 * 10**9 - 50 * MS, 9 * 10**9))
        self.assertIn("30", cause)

    def test_an_overrun_closes_half_a_second_after_BUDGET_OK(self) -> None:
        recs = [self.rec("FAULT_RX", 5 * 10**9, fault_id=10), self.rec("BUDGET_OK", 9 * 10**9)]
        (lo, hi, _), = fcq.fault_windows(recs)
        self.assertEqual(hi, 9 * 10**9 + 500 * MS)

    def test_without_a_restart_or_BUDGET_OK_the_window_is_3_s(self) -> None:
        (lo, hi, _), = fcq.fault_windows([self.rec("FAULT_RX", 5 * 10**9, fault_id=40)])
        self.assertEqual(hi, 8 * 10**9)

    def test_no_FAULT_RX_means_no_window_and_extra_windows_are_added(self) -> None:
        self.assertEqual(fcq.fault_windows([self.rec("START", 10**9)]), [])
        extra = [(1, 2, "step 11")]
        self.assertEqual(fcq.fault_windows([], extra), extra)

    def test_records_of_other_sources_are_ignored(self) -> None:
        recs = [{"src": "esc", "event": "FAULT_RX", "t_mono_ns": 10**9}]
        self.assertEqual(fcq.fault_windows(recs), [])


if __name__ == "__main__":
    unittest.main()
