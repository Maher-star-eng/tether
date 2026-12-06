# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Checks of analyze_missed_frames.py with made-up traces whose answers are known.

Run: python3 -m unittest apps/flightctl/test/test_analyze_missed_frames.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_missed_frames as amf  # noqa: E402

MS = 1_000_000


def make_trace(n: int, fresh_at: dict[int, int], arm: int = 20, every: int = 2, start_ns: int = 10**12,
               host_ns: dict[int, int] | None = None, guest_ns=None):
    """Rows for n host steps; fresh_at maps a row to the heartbeat of the command read there.

    The ESC rules of host/sim/esc.py are applied: stale is the time since the last fresh command, a miss is a
    step with stale >= every ms. Frames are published every `every` steps, host_seq = 2 x frame.
    """
    cols = {k: [] for k in ("step", "sim_ns", "t_host_start_ns", "t_host_end_ns", "host_seq", "guest_seq",
                            "heartbeat", "guest_mono_ns", "fresh", "missed", "stale_ns", "mode")}
    last_fresh_row, seq, hb, guest = None, 0, -1, -1
    for i in range(n):
        t = (host_ns or {}).get(i, start_ns + i * MS)
        fresh = i in fresh_at
        if fresh:
            seq += 2
            hb = fresh_at[i]
            guest = guest_ns(i) if guest_ns else 5 * 10**11 + i * MS
        mode = 1 if i >= arm else 0
        stale = missed = 0
        if mode == 1:
            if fresh or last_fresh_row is None:
                last_fresh_row = i if fresh else last_fresh_row
            else:
                stale = (i - last_fresh_row) * MS
                missed = int(stale >= every * MS)
        elif fresh:
            last_fresh_row = i
        for k, v in (("step", i), ("sim_ns", i * MS), ("t_host_start_ns", t), ("t_host_end_ns", t + 50_000),
                     ("host_seq", 2 * (i // every)), ("guest_seq", seq if seq else -1), ("heartbeat", hb),
                     ("guest_mono_ns", guest), ("fresh", int(fresh)), ("missed", missed), ("stale_ns", stale),
                     ("mode", mode)):
            cols[k].append(v)
    meta = {"format": amf.FORMAT, "columns": list(cols), "dtype": "int64", "byteorder": sys.byteorder,
            "rows": n, "publish_every": every, "step_ns": MS}
    return meta, cols


class KnownAnswers(unittest.TestCase):
    def test_one_long_gap(self) -> None:
        # a command every 2nd row, except that rows 200, 202, 204 have none: stale grows to 7 ms (rows 200..205)
        fresh = {i: i // 2 for i in range(0, 400, 2) if i not in (200, 202, 204)}
        a = amf.analyse(*make_trace(400, fresh))
        self.assertEqual(a["missed_frames"]["missed"], 6)
        self.assertEqual(a["2_stale_age_at_missed_steps"]["histogram_ms"], {"2": 1, "3": 1, "4": 1, "5": 1, "6": 1, "7": 1})
        self.assertEqual(a["2_stale_age_at_missed_steps"]["longest_ms"], 7)
        ev = a["5_clustering"]["miss_events"]
        self.assertEqual(ev["events"], 1)
        self.assertEqual(ev["missed_steps_per_event_histogram"], {"6": 1})
        self.assertTrue(ev["adds_up_to_the_simulators_count"])
        self.assertEqual(ev["missed_steps_in_single_step_events"], 0)
        self.assertEqual(ev["missed_steps_in_gaps_of_5_steps_or_more"], 6)
        self.assertEqual([(g["gap_steps"], g["frames_never_answered_in_it"]) for g in ev["gaps_of_5_steps_or_more"]],
                         [(8, 3)])
        self.assertEqual(a["2_stale_age_at_missed_steps"]["missed_steps_if_a_miss_needed_a_command_at_least_3_ms_old"], 5)
        self.assertEqual(a["1_frames_never_answered"]["run_lengths_of_consecutive_unanswered_frames"], [3])
        self.assertEqual(a["5_clustering"]["episodes"], 1)
        self.assertEqual(a["3_interval_between_fresh_commands"]["host_clock_whole_ms_histogram"]["5+"], 1)  # one 8 ms gap
        # frames 100..102 were published while no command came: their numbers never appear as a heartbeat
        self.assertEqual(a["1_frames_never_answered"]["never_answered"], 3)

    def test_three_ms_gaps_are_one_miss_each_and_two_clusters(self) -> None:
        rows = [i for i in range(0, 600, 2)]
        for r in (100, 400):  # commands at 98, 101 (a 3 ms gap) and 398, 401
            rows[rows.index(r)] = r + 1
        fresh = {i: i // 2 for i in rows}
        a = amf.analyse(*make_trace(600, fresh))
        self.assertEqual(a["missed_frames"]["missed"], 2)
        self.assertEqual(a["2_stale_age_at_missed_steps"]["histogram_ms"], {"2": 2})
        self.assertEqual(a["5_clustering"]["episodes"], 2)
        self.assertEqual(a["5_clustering"]["miss_events"]["events"], 2)
        hist = a["3_interval_between_fresh_commands"]["host_clock_whole_ms_histogram"]
        self.assertEqual((hist["1"], hist["3"]), (2, 2))

    def test_episodes_merge_below_50_ms(self) -> None:
        times = [0, 10 * MS, 59 * MS, 200 * MS, 249 * MS, 400 * MS]
        groups = amf.episodes_of(times, 50.0)
        self.assertEqual([len(g) for g in groups], [3, 2, 1])
        self.assertEqual(len(amf.episodes_of(times, 10.0)), 6)  # 10 ms apart is not "less than 10 ms"

    def test_unanswered_frames_and_overwritten_commands(self) -> None:
        # heartbeats skip frame 60 and one command (guest_seq jumps by 4) is never read by the host
        fresh = {i: i // 2 for i in range(0, 300, 2) if i != 120}
        meta, cols = make_trace(300, fresh)
        a = amf.analyse(meta, cols)
        self.assertEqual(a["1_frames_never_answered"]["never_answered"], 1)
        self.assertEqual(a["1_frames_never_answered"]["first_ones"][0]["frame"], 60)
        self.assertEqual(a["1_frames_never_answered"]["commands_the_guest_overwrote_before_the_host_read_them"], 0)
        i = cols["fresh"].index(1, 130)
        for j in range(i, len(cols["guest_seq"])):
            cols["guest_seq"][j] += 2  # one more command written than read from here on
        a = amf.analyse(meta, cols)
        self.assertEqual(a["1_frames_never_answered"]["commands_the_guest_overwrote_before_the_host_read_them"], 1)

    def test_age_and_stalls(self) -> None:
        fresh = {i: max(0, i // 2 - (1 if i % 8 == 0 else 0)) for i in range(0, 400, 2)}
        host = {i: 10**12 + i * MS + (300 * MS if i >= 250 else 0) for i in range(400)}  # a 300 ms stall at row 250
        a = amf.analyse(*make_trace(400, fresh, host_ns=host))
        ages = a["4_command_age_in_frames_at_acceptance"]["histogram"]
        self.assertEqual(ages["0"] + ages["1"], a["fresh_commands_after_arming"])
        self.assertGreater(ages["1"], 20)
        stalls = a["6_stalls_and_host_pacing"]["stalls_over_100_ms_in_the_trace"]
        self.assertEqual([s["source"] for s in stalls], ["step_trace_host_step_gap"])
        self.assertAlmostEqual(stalls[0]["gap_ms"], 301.0, delta=0.5)

    def test_file_round_trip(self) -> None:
        meta, cols = make_trace(50, {i: i // 2 for i in range(0, 50, 2)})
        values = array("q")
        for i in range(50):
            values.extend(cols[name][i] for name in meta["columns"])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.bin"
            import json
            p.write_bytes(json.dumps(meta).encode() + b"\n" + values.tobytes())
            meta2, cols2 = amf.read_trace(p)
        self.assertEqual(cols2, cols)
        self.assertEqual(meta2["rows"], 50)


class PhaseSlipModel(unittest.TestCase):
    """The prediction itself: two 1 ms grids whose rates differ by e give about e x 1000 gaps per second."""

    def run_model(self, e: float, n: int = 20_000):
        g = MS / (1.0 + e)  # the guest's tick in host time
        latency = 0.30 * MS  # compute and write
        ticks_from = 0.37 * MS
        answered: dict[int, float] = {}
        f = 1
        while 2 * f * MS < n * MS - 10 * MS:
            publish = 2 * f * MS
            j = max(0, int((publish - ticks_from) // g))
            tick = ticks_from + j * g
            while tick < publish:
                tick += g
            answered[f] = tick + latency
            f += 1
        visible: dict[int, list[int]] = {}
        for fr, when in answered.items():
            row = int(-(-when // MS))  # first host step at or after the command is written
            visible.setdefault(row, []).append(fr)
        fresh = {row: max(frs) for row, frs in visible.items()}  # the host sees only the newest of two
        guest = lambda i: int(5 * 10**11 + (i * MS) * (1.0 + e))  # noqa: E731  guest stamp at host time i ms
        return amf.analyse(*make_trace(n, fresh, arm=50, guest_ns=guest))

    def test_two_percent_fast_guest(self) -> None:
        a = self.run_model(0.02)
        fit = a["clock_rate_guest_against_host"]["whole_run_fit"]
        self.assertAlmostEqual(fit["relative_difference_e_percent"], 2.0, delta=0.1)
        whole = a["phase_slip_prediction"]["whole_run"]
        self.assertAlmostEqual(whole["observed_single_step_events_per_second"], whole["predicted_events_per_second"],
                               delta=1.5)
        self.assertAlmostEqual(whole["observed_median_spacing_ms_between_events"], whole["predicted_beat_ms"], delta=2.0)
        win = a["phase_slip_prediction"]["window_by_window"]
        self.assertAlmostEqual(win["observed_over_predicted"], 1.0, delta=0.15)
        # the model stops answering 10 ms before the end, which leaves two frames unanswered and a 10 ms tail
        self.assertLess(a["1_frames_never_answered"]["percent"], 0.1)
        self.assertGreaterEqual(a["2_stale_age_at_missed_steps"]["histogram_ms"]["2"], 395)
        self.assertAlmostEqual(a["missed_frames"]["percent"], 2.0, delta=0.4)
        self.assertEqual(a["phase_slip_prediction"]["one_ms_gaps_between_fresh_commands"],
                         a["phase_slip_prediction"]["three_ms_gaps_between_fresh_commands"])

    def test_slower_guest_gives_the_same_rate(self) -> None:
        a = self.run_model(-0.01)
        self.assertAlmostEqual(a["clock_rate_guest_against_host"]["whole_run_fit"]["relative_difference_e_percent"],
                               -1.0, delta=0.1)
        self.assertAlmostEqual(a["phase_slip_prediction"]["window_by_window"]["observed_over_predicted"], 1.0, delta=0.2)

    def test_run_lengths(self) -> None:
        self.assertEqual(amf.run_lengths([3, 4, 5, 9, 12, 13]), [3, 1, 2])
        self.assertEqual(amf.run_lengths([]), [])


if __name__ == "__main__":
    unittest.main()
