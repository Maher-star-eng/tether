"""Offline tests of the FLIGHT-01 counting and pass rules."""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
import unittest

import run_flight30_qemu as f


def ev(src, name, **kw):
    return {"src": src, "event": name, "t_mono_ns": 1, **kw}


class Counts(unittest.TestCase):
    def test_a_quiet_window_has_all_counts_zero_and_passes(self):
        records = [ev("sim-bridge", "STATS", fresh_cmds=5), ev("flightctl", "HEARTBEAT")]
        counts = f.count_false_recoveries(records)
        self.assertEqual(set(counts.values()), {0})
        self.assertTrue(all(f.check_flight(counts, f.WINDOW_S).values()))

    def test_each_false_recovery_signal_fails_on_its_own(self):
        signals = {
            "ham_restarts_flightctl_START": ev("flightctl", "START", pid=9),
            "kicker_CTL_DIED_HANG_OVERRUN_RECOVERED": ev("kicker", "HANG"),
            "kicker_KICKS_WITHHELD": ev("kicker", "KICKS_WITHHELD"),
            "qmp_WATCHDOG": ev("qmp", "WATCHDOG"),
            "qmp_RESET": ev("qmp", "RESET"),
            "esc_safe_state_entries": ev("esc", "MODE", to="SAFE"),
            "esc_mode_changes_any": ev("esc", "MODE", to="GUEST"),
        }
        for key, record in signals.items():
            for kicker_name in (("CTL_DIED", "OVERRUN", "RECOVERED") if key.startswith("kicker_CTL") else (None,)):
                r = {**record, "event": kicker_name} if kicker_name else record
                counts = f.count_false_recoveries([r])
                self.assertEqual(counts[key], 1, (key, r))
                self.assertFalse(f.check_flight(counts, f.WINDOW_S)[f"{key}_is_0"], key)

    def test_an_unrelated_event_is_not_counted(self):
        self.assertEqual(set(f.count_false_recoveries([ev("kicker", "BEAT"), ev("qmp", "SHUTDOWN")]).values()), {0})

    def test_the_full_window_is_required_at_the_limit(self):
        counts = f.count_false_recoveries([])
        name = f"observed_the_full_{f.WINDOW_S}_s"
        self.assertTrue(f.check_flight(counts, f.WINDOW_S)[name])
        self.assertFalse(f.check_flight(counts, f.WINDOW_S - 0.1)[name])


class Poses(unittest.TestCase):
    def test_extremes_and_empty(self):
        poses = [{"dist_m": 0.01, "tilt_deg": 0.5, "mode": "GUEST"}, {"dist_m": 0.04, "tilt_deg": 1.5, "mode": "GUEST"}]
        self.assertEqual(f.pose_extremes(poses)["max_dist_m"], 0.04)
        self.assertEqual(f.pose_extremes(poses)["max_tilt_deg"], 1.5)
        self.assertEqual(f.pose_extremes([])["samples"], 0)


class Gaps(unittest.TestCase):
    def test_every_gap_of_a_fault_free_run_is_a_guest_pause(self):
        diag = {"vm_stalls_over_100_ms": [1], "command_gaps_of_5_or_more_host_steps": [{"label": "fault_gap", "gap_steps": 6}]}
        out = f.as_guest_pauses(diag)
        self.assertEqual(out["command_gaps_of_5_or_more_host_steps"], [{"label": "guest_pause", "gap_steps": 6}])
        self.assertEqual(out["vm_stalls_over_100_ms"], [1])


class RulesAsWritten(unittest.TestCase):
    def test_the_window_is_thirty_minutes(self):
        self.assertEqual(f.WINDOW_S, 30 * 60)


if __name__ == "__main__":
    unittest.main()
