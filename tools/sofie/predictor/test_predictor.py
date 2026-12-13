"""Offline tests of the SOFIE-03 labelling, features and scores.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
import math
import unittest

import numpy as np

import dataset
import score
import sofie04

S = dataset.SEC
MS = 1_000_000


def feat(t, cpu=100, **kw):
    base = {"cpu_permille": cpu, "passes": 5, "passes_at_low_prio": 0, "frames": 5, "timeouts": 0,
            "max_interarrival_us": 2100}
    return {"src": "flightctl", "event": "FEATURES", "t_mono_ns": t, **base, **kw}


def ev(src, event, t, **kw):
    return {"src": src, "event": event, "t_mono_ns": t, **kw}


class Faults(unittest.TestCase):
    def test_each_deadline_miss_gets_its_own_detector_and_crash_is_not_one(self):
        records = [ev("flightctl", "FAULT_RX", S, fault=1, fault_id=1),  # crash
                   ev("flightctl", "FAULT_RX", 2 * S, fault=3, fault_id=2), ev("kicker", "HANG", 2 * S + 1),
                   ev("kicker", "OVERRUN", 3 * S),
                   ev("flightctl", "FAULT_RX", 4 * S, fault=2, fault_id=3), ev("kicker", "HANG", 4 * S + 300 * MS),
                   ev("seu-inject", "STALL_BEGIN", 6 * S, fault_id=4), ev("qmp", "WATCHDOG", 7 * S)]
        got = dataset.deadline_faults(records)
        self.assertEqual([(f["kind"], f["detection"]) for f in got],
                         [("overrun", 3 * S), ("hang", 4 * S + 300 * MS), ("stall", 7 * S)])


class Labels(unittest.TestCase):
    def test_positive_is_onset_to_detection_and_one_second_after_is_left_out(self):
        records = [feat(t) for t in (900 * MS, S, 1500 * MS, 2 * S - 1, 2 * S, 3 * S - 1, 3 * S)]
        records += [ev("flightctl", "FAULT_RX", S, fault=3, fault_id=1), ev("kicker", "OVERRUN", 2 * S)]
        d = dataset.build(records)
        self.assertEqual(d["y"].tolist(), [0, 1, 1, 1, 0, 0, 0])
        self.assertEqual(d["use"].tolist(), [True, True, True, True, False, False, True])

    def test_a_fault_with_no_detection_labels_nothing(self):
        d = dataset.build([feat(2 * S), ev("flightctl", "FAULT_RX", S, fault=3, fault_id=1)])
        self.assertEqual((d["y"].tolist(), d["faults"]), ([0], []))


class Features(unittest.TestCase):
    def test_means_cover_ten_windows_and_restart_with_the_process(self):
        records = [feat(i * MS, cpu=i) for i in range(1, 13)]
        records += [ev("flightctl", "START", 13 * MS), feat(14 * MS, cpu=500)]
        x = dataset.build(records)["x"]
        mean_cpu = dataset.NAMES.index("mean10_cpu_permille")
        self.assertEqual(x[0, mean_cpu], 1)
        self.assertEqual(x[11, mean_cpu], sum(range(3, 13)) / 10)
        self.assertEqual(x[12, mean_cpu], 500)
        self.assertEqual(x.shape, (13, 12))


class Sofie04(unittest.TestCase):
    def test_slopes_are_the_change_over_five_windows_of_one_process(self):
        records = [feat(i * MS, cpu=10 * i) for i in range(1, 9)]
        records += [ev("flightctl", "START", 9 * MS), feat(10 * MS, cpu=500), feat(11 * MS, cpu=530)]
        x = dataset.build(records, slopes=True)["x"]
        i = dataset.SLOPE_NAMES.index("slope5_cpu_permille")
        self.assertEqual(x.shape, (10, 24))
        self.assertEqual([x[n, i] for n in (0, 1, 5, 7, 8, 9)], [0, 10, 50, 50, 0, 30])
        m = dataset.SLOPE_NAMES.index("slope5_mean10_cpu_permille")
        self.assertEqual(x[7, m], 45 - 20)
        self.assertEqual(dataset.build(records)["x"].tolist(), x[:, :12].tolist())

    def test_creep_faults_and_their_detectors(self):
        records = [ev("flightctl", "FAULT_RX", S, fault=5, fault_id=1), ev("kicker", "OVERRUN", 5 * S),
                   ev("seu-inject", "STALL_BEGIN", 6 * S, fault_id=2, ramp_ms=3000),
                   ev("kicker", "HANG", 8 * S), ev("qmp", "WATCHDOG", 10 * S)]
        got = dataset.deadline_faults(records)
        self.assertEqual([(f["kind"], f["detection"]) for f in got],
                         [("creep-overrun", 5 * S), ("creep-stall", 10 * S)])

    def test_true_and_false_warnings_and_lead_with_unwarned_faults_as_zero(self):
        faults = [{"kind": "creep-overrun", "onset": S, "detection": 5 * S},
                  {"kind": "creep-stall", "onset": 10 * S, "detection": 15 * S}]
        t = np.array([500 * MS, 3 * S, 4 * S])
        r = sofie04.warning_scores(t, np.array([1.0, 1.0, 1.0]), 0.5, faults, 360_000)
        self.assertEqual((r["warnings"], r["true_warnings"], r["false_warnings"]), (3, 2, 1))
        self.assertEqual(r["false_warnings_per_hour"], 1.0)
        self.assertEqual(r["per_class"]["creep-overrun"]["median_lead_ms"], 2000.0)
        self.assertEqual(r["per_class"]["creep-stall"]["median_lead_ms"], 0.0)
        self.assertEqual(r["creep_median_lead_ms"], 1000.0)
        faults[0]["kicker"] = 4 * S
        r = sofie04.warning_scores(t, np.array([1.0, 1.0, 1.0]), 0.5, faults, 360_000)
        self.assertEqual(r["per_class"]["creep-overrun"]["median_lead_over_kicker_ms"], 1000.0)
        self.assertNotIn("median_lead_over_kicker_ms", r["per_class"]["creep-stall"])

    def test_better_needs_more_lead_and_no_more_false_warnings_than_both(self):
        def res(mlp_lead, mlp_false):
            base = {"creep_median_lead_ms": 1000.0, "false_warnings": 5}
            return {"mlp": {"creep_median_lead_ms": mlp_lead, "false_warnings": mlp_false},
                    "baseline_cpu_threshold": base, "baseline_cpu_slope": base}
        self.assertTrue(sofie04.better(res(1001.0, 5)))
        self.assertFalse(sofie04.better(res(1000.0, 0)))
        self.assertFalse(sofie04.better(res(2000.0, 6)))


class Scores(unittest.TestCase):
    def test_auc(self):
        self.assertEqual(score.auc(np.array([0, 0, 1, 1]), np.array([1, 2, 3, 4])), 1.0)
        self.assertEqual(score.auc(np.array([1, 1, 0, 0]), np.array([1, 2, 3, 4])), 0.0)
        self.assertEqual(score.auc(np.array([0, 1]), np.array([5, 5])), 0.5)
        self.assertTrue(math.isnan(score.auc(np.array([0, 0]), np.array([1, 2]))))

    def test_f1_threshold_separates(self):
        y, p = np.array([0, 0, 0, 1, 1]), np.array([0.1, 0.2, 0.3, 0.8, 0.9])
        th = score.f1_threshold(y, p)
        self.assertTrue(0.3 < th < 0.8, th)

    def test_warning_runs_split_on_a_quiet_window_or_a_long_gap(self):
        t = np.array([0, 10, 20, 30, 40, 500]) * MS
        p = np.array([1, 1, 0, 1, 1, 1])
        self.assertEqual(score.warnings(t, p, 0.5), [(0, 10 * MS), (30 * MS, 40 * MS), (500 * MS, 500 * MS)])

    def test_event_scores(self):
        faults = [{"kind": "overrun", "onset": S, "detection": 2 * S}, {"kind": "hang", "onset": 6 * S, "detection": 6 * S + 300 * MS}]
        t = np.array([1500 * MS, 1510 * MS, 4 * S])
        r = score.event_scores(t, np.array([1.0, 1.0, 1.0]), 0.5, faults)
        self.assertEqual((r["warnings"], r["warnings_followed_by_a_detection"], r["faults_warned"]), (2, 1, 1))
        self.assertEqual(r["precision"], 0.5)
        self.assertEqual(r["recall"], 0.5)
        self.assertEqual(r["median_lead_ms"], 500.0)
        self.assertEqual(r["per_class"]["hang"]["recall"], 0.0)


if __name__ == "__main__":
    unittest.main()
