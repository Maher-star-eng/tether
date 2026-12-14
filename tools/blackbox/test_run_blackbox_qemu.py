# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host unit tests for tools/blackbox/run_blackbox_qemu.py pure check rules (BLACKBOX-01)."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import run_blackbox_qemu as bb  # noqa: E402


class BlackBoxRunnerRuleTests(unittest.TestCase):
    def test_parse_jsonl_event_handles_nested_autopsy_json(self) -> None:
        sample = (
            '# ./tetherctl autopsy\n'
            '{"t_mono_ns":1,"src":"tetherctl","event":"autopsy",'
            '"watchdog":{"verdict":"VCPU_STARVATION","culprit_name":"seu-inject"},"pause":null}\n'
        )
        got = bb.parse_jsonl_event(sample, "tetherctl", "autopsy")
        self.assertEqual(got["watchdog"]["verdict"], "VCPU_STARVATION")

    def test_traceprinter_check_passes_clean_and_catches_errors_or_missing_names(self) -> None:
        fake_stdout = "\n".join(
            ["TRACEPRINTER version 1.02", "name:seu-inject", "name:kicker", "name:flightctl"]
            + [f"t:0x{1000 + i:x} CPU:00 THREAD :THRUNNING pid:300 tid:1" for i in range(150)]
        )
        chk, info = bb.check_traceprinter_result(
            0, fake_stdout, "", ("seu-inject", "kicker", "flightctl")
        )
        self.assertTrue(all(chk.values()), chk)
        self.assertEqual(info["error_lines"], [])

        chk_err, _ = bb.check_traceprinter_result(
            0, fake_stdout + "\nTRACEPRINTER: corrupt buffer", "", ("seu-inject",)
        )
        self.assertFalse(chk_err["traceprinter_zero_parse_or_corrupt_errors"])

        chk_miss, _ = bb.check_traceprinter_result(0, fake_stdout, "", ("missing-daemon",))
        self.assertFalse(chk_miss["traceprinter_resolves_missing-daemon"])

    def test_scenario_1_stall_rules(self) -> None:
        tp = {"traceprinter_exit_0": True}
        host_bb = {
            "decode_ms_host": 2.36,
            "verdict": "VCPU_STARVATION",
            "culprit": "seu-inject",
            "culprit_prio": 253,
            "victim": "kicker",
            "starved_ms": 950.0,
            "kev_bytes": 1_051_995,
        }
        guest_aut = {
            "watchdog": {
                "verdict": "VCPU_STARVATION",
                "culprit_name": "seu-inject",
                "culprit_prio": 253,
                "total_events": 63_847,
            }
        }
        guest_ev = {"verdict": "VCPU_STARVATION"}
        dump_kev = {"bytes": 1_051_995}

        chk = bb.check_scenario_1_stall(host_bb, guest_aut, guest_ev, dump_kev, tp, 0)
        self.assertTrue(all(chk.values()), chk)

        slow_host = dict(host_bb, decode_ms_host=5.5)
        self.assertFalse(
            bb.check_scenario_1_stall(slow_host, guest_aut, guest_ev, dump_kev, tp, 0)[
                "host_qmp_decode_under_5ms"
            ]
        )

    def test_scenario_2_kd01_and_scenario_3_restart_storm_rules(self) -> None:
        tp = {"traceprinter_exit_0": True}
        chk2 = bb.check_scenario_2_kd01(
            {"decode_ms_host": 1.9, "verdict": "SUPERVISOR_KILLED", "victim": "kicker", "kill_to_bite_ms": 1008.4},
            {
                "watchdog": {
                    "verdict": "SUPERVISOR_KILLED",
                    "victim_name": "kicker",
                    "signal_num": 9,
                    "kill_to_bite_ns": 1_008_400_000,
                    "flightctl_frames_after_kill": 498,
                }
            },
            tp,
        )
        self.assertTrue(all(chk2.values()), chk2)

        chk3 = bb.check_scenario_3_restart_storm(
            {"decode_ms_host": 2.1, "verdict": "RESTART_STORM"},
            {"watchdog": {"verdict": "RESTART_STORM", "respawn_count": 4, "respawn_pids": [301, 302, 303, 304]}},
            {"reason": "too_many_recoveries"},
            tp,
        )
        self.assertTrue(all(chk3.values()), chk3)

    def test_scenario_4_negative_control_and_scenario_5_pause01_and_scenario_6_ab(self) -> None:
        hdr_a = {"boot_nonce": 0x1234, "same_boot_restarts": 0, "active_bank": 1, "frozen_bank": 0, "has_frozen_autopsy": 1}
        hdr_b = {"boot_nonce": 0x1234, "same_boot_restarts": 1, "active_bank": 1, "frozen_bank": 0, "has_frozen_autopsy": 1}
        chk4 = bb.check_scenario_4_negative_control(
            hdr_a,
            hdr_b,
            [],
            {"watchdog": {"verdict": "VCPU_STARVATION", "culprit_name": "seu-inject"}},
            True,
        )
        self.assertTrue(all(chk4.values()), chk4)

        chk5 = bb.check_scenario_5_pause01(
            {"pause": {"verdict": "GUEST_PREEMPTION", "events_in_gap": 84, "irqs_in_window": 28, "scan_duration_ns": 22_400}},
            {"verdict": "HYPERVISOR_VCPU_STEAL", "events_in_gap": 0, "max_gap_ms": 9.4},
            {"scan_duration_ns": 24_800},
        )
        self.assertTrue(all(chk5.values()), chk5)

        m_off = {"driver_threads": 1, "rate_hz": 499.8, "missed_share": 0.0005, "echo_p99_ns": 2_310_000}
        m_on = {"driver_threads": 1, "rate_hz": 499.7, "missed_share": 0.0006, "echo_p99_ns": 2_340_000}
        chk6 = bb.check_scenario_6_overhead_ab(m_off, m_on)
        self.assertTrue(all(chk6.values()), chk6)


if __name__ == "__main__":
    unittest.main()
