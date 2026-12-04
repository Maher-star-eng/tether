# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Pure-Python unit tests for host/sim/esc.py (no MuJoCo dependency).

Run: python3 -m unittest discover -s host/sim -p "test_esc.py" -v
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import esc  # noqa: E402

MS_NS: int = 1_000_000
HOVER_U: tuple[float, float, float, float] = (0.41, 0.41, 0.41, 0.41)


class EscStateMachineTests(unittest.TestCase):
    def _arm(
        self,
        e: esc.EscModel,
        motors: tuple[float, float, float, float] = HOVER_U,
        start_seq: int = 2,
        start_ns: int = 0,
    ) -> tuple[int, int]:
        seq = start_seq
        t_ns = start_ns
        for idx in range(esc.ARM_FRESH_N):
            t_ns += MS_NS
            mode = e.step(t_ns, motors, seq, safe_state_req=False)
            if idx < esc.ARM_FRESH_N - 1:
                self.assertEqual(mode, esc.EscMode.DISARMED)
                self.assertEqual(e.motors, esc.ZERO_MOTORS)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.GUEST)
        self.assertEqual(e.motors, motors)
        return seq, t_ns

    def test_arming_requires_50_consecutive_fresh_valid_cmds(self) -> None:
        e = esc.EscModel()
        self.assertEqual(e.mode, esc.EscMode.DISARMED)
        self.assertEqual(e.motors, esc.ZERO_MOTORS)

        # 49 fresh valid commands must NOT arm; a missing frame resets the count.
        seq = 2
        t_ns = 0
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.DISARMED)
        self.assertEqual(e.motors, esc.ZERO_MOTORS)

        # Missing frame (same seq repeated) resets consecutive counter.
        t_ns += MS_NS
        e.step(t_ns, HOVER_U, seq - 2)
        self.assertEqual(e.mode, esc.EscMode.DISARMED)

        # Another 49 fresh commands still disarmed; 50th arms into GUEST.
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.DISARMED)

        t_ns += MS_NS
        e.step(t_ns, HOVER_U, seq)
        self.assertEqual(e.mode, esc.EscMode.GUEST)
        self.assertEqual(e.motors, HOVER_U)
        self.assertEqual(len(e.mode_changes), 1)
        self.assertEqual(e.mode_changes[0]["from"], "DISARMED")
        self.assertEqual(e.mode_changes[0]["to"], "GUEST")

    def test_disarmed_ignores_trigger_safe_and_flag_and_blocks_arming(self) -> None:
        e = esc.EscModel()
        t_ns = MS_NS

        # 1. trigger_safe while DISARMED keeps DISARMED, motors 0, one TRIGGER_IGNORED event.
        entered = e.trigger_safe(
            source="qmp_watchdog",
            fault_id="f-disarmed",
            tier=3,
            sim_time_ns=t_ns,
        )
        self.assertFalse(entered)
        self.assertEqual(e.mode, esc.EscMode.DISARMED)
        self.assertEqual(e.motors, esc.ZERO_MOTORS)
        self.assertEqual(e.safe_entries, 0)
        ignored = [ev for ev in e.events if ev["event"] == "TRIGGER_IGNORED"]
        self.assertEqual(len(ignored), 1)
        self.assertEqual(ignored[0]["mode"], "DISARMED")
        self.assertEqual(ignored[0]["fault_id"], "f-disarmed")

        # 2. safe_state_req while DISARMED keeps DISARMED, motors 0, one TRIGGER_IGNORED event,
        #    and blocks arming even across >= 50 fresh valid commands.
        seq = 2
        for _ in range(esc.ARM_FRESH_N + 10):
            t_ns += MS_NS
            mode = e.step(t_ns, HOVER_U, seq, safe_state_req=True)
            seq += 2
            self.assertEqual(mode, esc.EscMode.DISARMED)
            self.assertEqual(e.motors, esc.ZERO_MOTORS)

        ignored = [ev for ev in e.events if ev["event"] == "TRIGGER_IGNORED"]
        self.assertEqual(len(ignored), 2)
        self.assertEqual(ignored[1]["mode"], "DISARMED")
        self.assertEqual(ignored[1]["reason"], "guest_safe_state_req")
        self.assertEqual(ignored[1]["tier"], 2)
        self.assertEqual(len(e.mode_changes), 0)

        # Once flag clears, arming still requires a full 50 consecutive fresh valid commands.
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq, safe_state_req=False)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.DISARMED)
        t_ns += MS_NS
        e.step(t_ns, HOVER_U, seq, safe_state_req=False)
        self.assertEqual(e.mode, esc.EscMode.GUEST)

    def test_hold_last_on_missing_cmd_and_stale_tracking(self) -> None:
        e = esc.EscModel()
        cmd_a = (0.31, 0.32, 0.33, 0.34)
        seq, t_ns = self._arm(e, motors=cmd_a)
        last_seq = seq - 2

        # 5 steps with unchanged guest_seq + 1 step with None (seqlock busy).
        for _ in range(5):
            t_ns += MS_NS
            e.step(t_ns, (0.9, 0.9, 0.9, 0.9), last_seq)
            self.assertEqual(e.mode, esc.EscMode.GUEST)
            self.assertEqual(e.motors, cmd_a)

        t_ns += MS_NS
        e.step(t_ns, None, None)
        self.assertEqual(e.mode, esc.EscMode.GUEST)
        self.assertEqual(e.motors, cmd_a)
        self.assertEqual(e.missed_frames, 6)
        self.assertAlmostEqual(e.max_stale_ms, 6.0, places=5)

        # Next fresh valid command updates motors and clears current stale_ns.
        cmd_b = (0.45, 0.46, 0.47, 0.48)
        t_ns += MS_NS
        e.step(t_ns, cmd_b, seq)
        self.assertEqual(e.motors, cmd_b)
        self.assertEqual(e.stale_ns, 0)
        self.assertAlmostEqual(e.max_stale_ms, 6.0, places=5)

    def test_invalid_commands_rejected_keep_last_valid_and_log_event(self) -> None:
        e = esc.EscModel()
        safe_cmd = (0.38, 0.39, 0.40, 0.41)
        seq, t_ns = self._arm(e, motors=safe_cmd)

        bad_vectors = [
            (math.nan, 0.4, 0.4, 0.4),
            (0.4, math.inf, 0.4, 0.4),
            (0.4, 0.4, -math.inf, 0.4),
            (-0.1, 0.4, 0.4, 0.4),
            (0.4, 0.4, 0.4, 1.1),
        ]
        for bad in bad_vectors:
            t_ns += MS_NS
            e.step(t_ns, bad, seq)
            self.assertEqual(e.mode, esc.EscMode.GUEST)
            self.assertEqual(e.motors, safe_cmd)
            seq += 2

        self.assertEqual(e.unsafe_cmds, 5)
        unsafe_events = [ev for ev in e.events if ev["event"] == "UNSAFE_CMD"]
        self.assertEqual(len(unsafe_events), 5)

        # Re-reading the same bad guest_seq must NOT log a second UNSAFE_CMD.
        t_ns += MS_NS
        e.step(t_ns, bad_vectors[-1], seq - 2)
        self.assertEqual(e.unsafe_cmds, 5)

    def test_trigger_safe_same_step_with_tier_and_fault_id(self) -> None:
        e = esc.EscModel()
        _, t_ns = self._arm(e)
        t_ns += MS_NS
        entered = e.trigger_safe(
            source="qmp_watchdog",
            fault_id="seu-007",
            tier=3,
            sim_time_ns=t_ns,
        )
        self.assertTrue(entered)
        self.assertEqual(e.mode, esc.EscMode.SAFE)
        self.assertEqual(e.safe_entries, 1)
        last_mc = e.mode_changes[-1]
        self.assertEqual(last_mc["src"], "esc")
        self.assertEqual(last_mc["event"], "MODE")
        self.assertEqual(last_mc["from"], "GUEST")
        self.assertEqual(last_mc["to"], "SAFE")
        self.assertEqual(last_mc["reason"], "qmp_watchdog")
        self.assertEqual(last_mc["fault_id"], "seu-007")
        self.assertEqual(last_mc["tier"], 3)

    def test_flag_enters_safe_and_fresh_cmds_ignored_while_safe(self) -> None:
        e = esc.EscModel()
        seq, t_ns = self._arm(e)

        t_ns += MS_NS
        mode = e.step(t_ns, HOVER_U, seq, safe_state_req=True)
        seq += 2
        self.assertEqual(mode, esc.EscMode.SAFE)
        self.assertEqual(e.safe_entries, 1)
        self.assertEqual(e.mode_changes[-1]["tier"], 2)

        fresh_before = e.fresh_cmds
        for _ in range(100):
            t_ns += MS_NS
            e.step(t_ns, (0.85, 0.85, 0.85, 0.85), seq, safe_state_req=False)
            seq += 2
            self.assertEqual(e.mode, esc.EscMode.SAFE)
            self.assertEqual(e.motors, esc.ZERO_MOTORS)
        self.assertEqual(e.fresh_cmds, fresh_before)

    def test_landed_motors_zero_rearm_200_with_gap_reset_and_trigger_ignored(self) -> None:
        e = esc.EscModel()
        seq, t_ns = self._arm(e)
        t_ns += MS_NS
        e.trigger_safe(source="fake-wdt", fault_id="wdt-1", tier=3, sim_time_ns=t_ns)

        t_ns += MS_NS
        e.notify_landed(sim_time_ns=t_ns)
        self.assertEqual(e.mode, esc.EscMode.LANDED)
        self.assertEqual(e.motors, esc.ZERO_MOTORS)

        # Further trigger_safe while LANDED is logged and ignored.
        t_ns += MS_NS
        entered = e.trigger_safe(
            source="qmp_watchdog",
            fault_id="wdt-2",
            tier=3,
            sim_time_ns=t_ns,
        )
        self.assertFalse(entered)
        self.assertEqual(e.mode, esc.EscMode.LANDED)
        self.assertEqual(e.safe_entries, 1)
        ignored = [ev for ev in e.events if ev["event"] == "TRIGGER_IGNORED"]
        self.assertEqual(len(ignored), 1)
        self.assertEqual(ignored[0]["fault_id"], "wdt-2")

        # 199 fresh valid commands -> still LANDED; a 1-step gap resets the count.
        for _ in range(esc.REARM_FRESH_N - 1):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq, safe_state_req=False)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.LANDED)
        self.assertEqual(e.motors, esc.ZERO_MOTORS)

        # Gap (same seq repeated).
        t_ns += MS_NS
        e.step(t_ns, HOVER_U, seq - 2, safe_state_req=False)
        self.assertEqual(e.mode, esc.EscMode.LANDED)

        # Another 199 fresh valid commands -> still LANDED; 200th re-arms to GUEST.
        rearm_cmd = (0.44, 0.44, 0.44, 0.44)
        for _ in range(esc.REARM_FRESH_N - 1):
            t_ns += MS_NS
            e.step(t_ns, rearm_cmd, seq, safe_state_req=False)
            seq += 2
        self.assertEqual(e.mode, esc.EscMode.LANDED)
        self.assertEqual(e.rearms, 0)

        t_ns += MS_NS
        e.step(t_ns, rearm_cmd, seq, safe_state_req=False)
        self.assertEqual(e.mode, esc.EscMode.GUEST)
        self.assertEqual(e.rearms, 1)
        self.assertEqual(e.motors, rearm_cmd)

    def test_500hz_arm_50_and_rearm_200_every_2_steps(self) -> None:
        e = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        st = e.stats()
        self.assertEqual(st["cmd_period_ms"], 2.0)
        self.assertEqual(st["arm_gap_ms"], 6.0)

        seq = 2
        t_ns = 0
        # 49 fresh commands spaced every 2 steps (with idle steps between) must stay DISARMED.
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            self.assertEqual(e.step(t_ns, HOVER_U, seq), esc.EscMode.DISARMED)
            seq += 2
            t_ns += MS_NS
            self.assertEqual(e.step(t_ns, HOVER_U, seq - 2), esc.EscMode.DISARMED)

        # 50th fresh command arms immediately.
        t_ns += MS_NS
        self.assertEqual(e.step(t_ns, HOVER_U, seq), esc.EscMode.GUEST)
        seq += 2
        self.assertEqual(e.fresh_cmds, esc.ARM_FRESH_N)

        # Enter SAFE -> LANDED and verify re-arm after exactly 200 commands at 500 Hz.
        t_ns += MS_NS
        e.trigger_safe(source="qmp_watchdog", fault_id="f-500", tier=3, sim_time_ns=t_ns)
        t_ns += MS_NS
        e.notify_landed(sim_time_ns=t_ns)
        self.assertEqual(e.mode, esc.EscMode.LANDED)

        for _ in range(esc.REARM_FRESH_N - 1):
            t_ns += MS_NS
            self.assertEqual(e.step(t_ns, HOVER_U, seq), esc.EscMode.LANDED)
            seq += 2
            t_ns += MS_NS
            self.assertEqual(e.step(t_ns, HOVER_U, seq - 2), esc.EscMode.LANDED)
        self.assertEqual(e.rearms, 0)

        t_ns += MS_NS
        self.assertEqual(e.step(t_ns, HOVER_U, seq), esc.EscMode.GUEST)
        self.assertEqual(e.rearms, 1)

    def test_500hz_arm_gap_6ms_ok_7ms_resets_and_invalid_or_safe_req_resets(self) -> None:
        # 6 ms gap does NOT reset arming count.
        e1 = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        seq = 2
        t_ns = 0
        for _ in range(40):
            t_ns += 2 * MS_NS
            e1.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e1.mode, esc.EscMode.DISARMED)
        # 5 idle 1 ms steps, then fresh command at +6 ms (inclusive boundary).
        for _ in range(5):
            t_ns += MS_NS
            e1.step(t_ns, HOVER_U, seq - 2)
        t_ns += MS_NS
        e1.step(t_ns, HOVER_U, seq)
        seq += 2
        # Need 9 more fresh commands (total 50).
        for _ in range(8):
            t_ns += 2 * MS_NS
            e1.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e1.mode, esc.EscMode.DISARMED)
        t_ns += 2 * MS_NS
        e1.step(t_ns, HOVER_U, seq)
        self.assertEqual(e1.mode, esc.EscMode.GUEST)

        # 7 ms gap (> 6 ms) DOES reset arming count.
        e2 = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        seq = 2
        t_ns = 0
        for _ in range(40):
            t_ns += 2 * MS_NS
            e2.step(t_ns, HOVER_U, seq)
            seq += 2
        for _ in range(6):
            t_ns += MS_NS
            e2.step(t_ns, HOVER_U, seq - 2)
        t_ns += MS_NS  # +7 ms since last fresh valid -> resets to 0, counts as 1
        e2.step(t_ns, HOVER_U, seq)
        seq += 2
        for _ in range(esc.ARM_FRESH_N - 2):  # 48 more -> 49 total since reset
            t_ns += 2 * MS_NS
            e2.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e2.mode, esc.EscMode.DISARMED)
        t_ns += 2 * MS_NS
        e2.step(t_ns, HOVER_U, seq)
        self.assertEqual(e2.mode, esc.EscMode.GUEST)

        # Invalid fresh command resets count.
        e3 = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        seq = 2
        t_ns = 0
        for _ in range(45):
            t_ns += 2 * MS_NS
            e3.step(t_ns, HOVER_U, seq)
            seq += 2
        t_ns += 2 * MS_NS
        e3.step(t_ns, (math.nan, 0.4, 0.4, 0.4), seq)
        seq += 2
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += 2 * MS_NS
            e3.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e3.mode, esc.EscMode.DISARMED)
        t_ns += 2 * MS_NS
        e3.step(t_ns, HOVER_U, seq)
        self.assertEqual(e3.mode, esc.EscMode.GUEST)

        # safe_state_req resets count even without a fresh command.
        e4 = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        seq = 2
        t_ns = 0
        for _ in range(45):
            t_ns += 2 * MS_NS
            e4.step(t_ns, HOVER_U, seq)
            seq += 2
        t_ns += MS_NS
        e4.step(t_ns, HOVER_U, seq - 2, safe_state_req=True)
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += 2 * MS_NS
            e4.step(t_ns, HOVER_U, seq, safe_state_req=False)
            seq += 2
        self.assertEqual(e4.mode, esc.EscMode.DISARMED)
        t_ns += 2 * MS_NS
        e4.step(t_ns, HOVER_U, seq, safe_state_req=False)
        self.assertEqual(e4.mode, esc.EscMode.GUEST)

    def test_500hz_guest_missed_frames_and_validation_and_1khz_default(self) -> None:
        # Validation errors.
        with self.assertRaises(ValueError):
            esc.EscModel(cmd_period_ns=0)
        with self.assertRaises(ValueError):
            esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=1 * MS_NS)

        # 500 Hz in GUEST: nominal every-2-ms commands give missed_frames == 0.
        e = esc.EscModel(cmd_period_ns=2 * MS_NS, arm_gap_ns=6 * MS_NS)
        seq = 2
        t_ns = 0
        for _ in range(esc.ARM_FRESH_N):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq)
            seq += 2
            if e.mode != esc.EscMode.GUEST:
                t_ns += MS_NS
                e.step(t_ns, HOVER_U, seq - 2)
        self.assertEqual(e.mode, esc.EscMode.GUEST)

        for _ in range(100):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq - 2)  # 1 ms stale < 2 ms period
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq)      # fresh at 2 ms
            seq += 2
        self.assertEqual(e.missed_frames, 0)

        # Silent guest makes missed_frames grow once stale_ns >= cmd_period_ns.
        for _ in range(10):
            t_ns += MS_NS
            e.step(t_ns, HOVER_U, seq - 2)
        self.assertEqual(e.missed_frames, 9)

        # Defaults (1 ms period, 1.5 ms gap): one missing step restarts arming count at 1.
        e_def = esc.EscModel()
        self.assertEqual(e_def.stats()["cmd_period_ms"], 1.0)
        self.assertEqual(e_def.stats()["arm_gap_ms"], 1.5)
        seq = 2
        t_ns = 0
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            e_def.step(t_ns, HOVER_U, seq)
            seq += 2
        t_ns += MS_NS
        e_def.step(t_ns, HOVER_U, seq - 2)  # 1 missing step
        for _ in range(esc.ARM_FRESH_N - 1):
            t_ns += MS_NS
            e_def.step(t_ns, HOVER_U, seq)
            seq += 2
        self.assertEqual(e_def.mode, esc.EscMode.DISARMED)
        t_ns += MS_NS
        e_def.step(t_ns, HOVER_U, seq)
        self.assertEqual(e_def.mode, esc.EscMode.GUEST)


if __name__ == "__main__":
    unittest.main(verbosity=2)
