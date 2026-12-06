# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host-side ESC safe-state state machine (pure Python; no MuJoCo dependency).

Sits between guest actuator commands from shared memory and the plant motors,
implementing TETHER's independent host safety gating (plan sections B7-B9;
docs/decisions.md ESC-01, ESC-03, HANG-01, THRESH-02):

  DISARMED -> GUEST -> SAFE -> LANDED -> GUEST (re-arm on ground)
                ^        |
                +--------+ (in-air hand-back after guest_safe_state_req
                            or esc_cmd_stale; never after tier-3 watchdog)

ARM_FRESH_N (50), HANDBACK_FRESH_N (100), and REARM_FRESH_N (200) are command
counts (50 ms / 100 ms / 200 ms at 1 kHz; 100 ms / 200 ms / 400 ms at 500 Hz).
Arming, in-air hand-back, and re-arming tolerate inter-command gaps up to
arm_gap_ns so guest control rates below the 1 kHz physics loop (such as the
500 Hz QNX loop, docs/decisions.md GATE-01) work cleanly. In GUEST mode,
missed_frames counts host steps on which the guest command was overdue (stale
for at least cmd_period_ns), and optional stale_safe_ns enters SAFE
independently of the guest once command silence reaches that threshold.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from enum import StrEnum
import math
import time
from typing import Any

ARM_FRESH_N: int = 50
REARM_FRESH_N: int = 200
# Provisional in-air hand-back thresholds (docs/decisions.md HANG-01, THRESH-02).
HANDBACK_FRESH_N: int = 100
HANDBACK_MAX_TILT_DEG: float = 20.0
HANDBACK_SAFE_REASONS: frozenset[str] = frozenset({"guest_safe_state_req", "esc_cmd_stale"})
TIER3_UPGRADE_SOURCES: frozenset[str] = frozenset({"qmp_watchdog", "fake-wdt"})
ZERO_MOTORS: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

clock_ns = time.perf_counter_ns


class EscMode(StrEnum):
    DISARMED = "DISARMED"
    GUEST = "GUEST"
    SAFE = "SAFE"
    LANDED = "LANDED"


def is_valid_motors(motors: Sequence[float]) -> bool:
    """Return True iff motors has 4 finite values all within [0.0, 1.0]."""
    if len(motors) != 4:
        return False
    for val in motors:
        fval = float(val)
        if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
            return False
    return True


class EscModel:
    """ESC command gate and mode state machine."""

    def __init__(
        self,
        initial_guest_seq: int = 0,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
        cmd_period_ns: int = 1_000_000,
        arm_gap_ns: int | None = None,
        stale_safe_ns: int | None = None,
    ) -> None:
        if isinstance(cmd_period_ns, bool) or not isinstance(cmd_period_ns, int) or cmd_period_ns < 1:
            raise ValueError(f"cmd_period_ns must be an int >= 1, got {cmd_period_ns!r}")
        resolved_arm_gap_ns = (cmd_period_ns * 3) // 2 if arm_gap_ns is None else arm_gap_ns
        if (
            isinstance(resolved_arm_gap_ns, bool)
            or not isinstance(resolved_arm_gap_ns, int)
            or resolved_arm_gap_ns < cmd_period_ns
        ):
            raise ValueError(
                f"arm_gap_ns must be an int >= cmd_period_ns ({cmd_period_ns}), got {arm_gap_ns!r}"
            )
        if stale_safe_ns is not None:
            if (
                isinstance(stale_safe_ns, bool)
                or not isinstance(stale_safe_ns, int)
                or stale_safe_ns < 0
            ):
                raise ValueError(
                    f"stale_safe_ns must be None or an int >= 0, got {stale_safe_ns!r}"
                )

        self.cmd_period_ns: int = cmd_period_ns
        self.arm_gap_ns: int = resolved_arm_gap_ns
        self.stale_safe_ns: int | None = (
            None if (stale_safe_ns is None or stale_safe_ns == 0) else stale_safe_ns
        )

        self.mode: EscMode = EscMode.DISARMED
        self._safe_reason: str | None = None
        self._last_seen_seq: int = initial_guest_seq
        self._last_valid_motors: tuple[float, float, float, float] = ZERO_MOTORS
        self._consec_fresh_valid: int = 0
        self._last_fresh_valid_sim_ns: int | None = None
        self._last_fresh_sim_ns: int | None = None
        self._stale_ns: int = 0
        self._max_stale_ns: int = 0
        self._prev_safe_req: bool = False
        self._event_sink = event_sink

        # Public counters.
        self.fresh_cmds: int = 0
        self.missed_frames: int = 0  # Host steps in GUEST with command stale >= cmd_period_ns.
        self.unsafe_cmds: int = 0
        self.safe_entries: int = 0
        self.stale_safe_entries: int = 0
        self.handbacks: int = 0
        self.rearms: int = 0

        self.events: list[dict[str, Any]] = []
        self.mode_changes: list[dict[str, Any]] = []

    @property
    def motors(self) -> tuple[float, float, float, float]:
        """Motor command for DISARMED, GUEST, or LANDED (SAFE uses SafeDescent)."""
        if self.mode == EscMode.GUEST:
            return self._last_valid_motors
        return ZERO_MOTORS

    @property
    def stale_ns(self) -> int:
        """Current time in ns since the last fresh valid command while in GUEST."""
        return self._stale_ns if self.mode == EscMode.GUEST else 0

    @property
    def max_stale_ms(self) -> float:
        """Maximum stale command duration observed in GUEST mode, in ms."""
        return round(self._max_stale_ns / 1_000_000.0, 6)

    def _emit(self, record: dict[str, Any]) -> None:
        self.events.append(record)
        if self._event_sink is not None:
            self._event_sink(record)

    def _transition(
        self,
        to_mode: EscMode,
        reason: str,
        sim_time_ns: int,
        fault_id: str | int | None = None,
        tier: int | None = None,
        t_mono_ns: int | None = None,
    ) -> None:
        prev = self.mode
        if prev == to_mode:
            return
        self.mode = to_mode
        self._consec_fresh_valid = 0
        self._last_fresh_valid_sim_ns = None
        if to_mode != EscMode.GUEST:
            self._stale_ns = 0
        if to_mode == EscMode.SAFE:
            self.safe_entries += 1
            self._safe_reason = reason
        else:
            self._safe_reason = None
            if prev == EscMode.LANDED and to_mode == EscMode.GUEST:
                self.rearms += 1
            elif prev == EscMode.SAFE and to_mode == EscMode.GUEST:
                self.handbacks += 1

        ev: dict[str, Any] = {
            "t_mono_ns": clock_ns() if t_mono_ns is None else t_mono_ns,
            "sim_time_ns": sim_time_ns,
            "src": "esc",
            "event": "MODE",
            "from": str(prev),
            "to": str(to_mode),
            "reason": reason,
            "fault_id": fault_id,
            "tier": tier,
        }
        self.mode_changes.append(ev)
        self._emit(ev)

    def trigger_safe(
        self,
        source: str,
        fault_id: str | int | None = None,
        tier: int = 3,
        sim_time_ns: int = 0,
        t_mono_ns: int | None = None,
    ) -> bool:
        """Enter SAFE immediately from GUEST; ignore (and log) in DISARMED or LANDED.

        Returns True if the ESC entered SAFE on this call.
        """
        mono = clock_ns() if t_mono_ns is None else t_mono_ns
        if self.mode in (EscMode.DISARMED, EscMode.LANDED):
            self._emit(
                {
                    "t_mono_ns": mono,
                    "sim_time_ns": sim_time_ns,
                    "src": "esc",
                    "event": "TRIGGER_IGNORED",
                    "mode": str(self.mode),
                    "reason": source,
                    "fault_id": fault_id,
                    "tier": tier,
                }
            )
            return False
        if self.mode == EscMode.SAFE:
            if (
                source in TIER3_UPGRADE_SOURCES
                and self._safe_reason not in TIER3_UPGRADE_SOURCES
            ):
                from_reason = self._safe_reason
                self._safe_reason = source
                self._consec_fresh_valid = 0
                self._last_fresh_valid_sim_ns = None
                self._emit(
                    {
                        "t_mono_ns": mono,
                        "sim_time_ns": sim_time_ns,
                        "src": "esc",
                        "event": "SAFE_UPGRADED",
                        "from_reason": from_reason,
                        "reason": source,
                        "fault_id": fault_id,
                        "tier": 3,
                    }
                )
            return False
        self._transition(
            EscMode.SAFE,
            reason=source,
            sim_time_ns=sim_time_ns,
            fault_id=fault_id,
            tier=tier,
            t_mono_ns=mono,
        )
        return True

    def notify_landed(
        self,
        sim_time_ns: int = 0,
        t_mono_ns: int | None = None,
    ) -> None:
        """Transition SAFE -> LANDED when SafeDescent confirms touchdown."""
        if self.mode != EscMode.SAFE:
            return
        self._last_valid_motors = ZERO_MOTORS
        self._transition(
            EscMode.LANDED,
            reason="safe_descent_landed",
            sim_time_ns=sim_time_ns,
            fault_id=None,
            tier=None,
            t_mono_ns=t_mono_ns,
        )

    def step(
        self,
        sim_time_ns: int,
        motors: Sequence[float] | None,
        guest_seq: int | None,
        safe_state_req: bool = False,
        t_mono_ns: int | None = None,
        tilt_deg: float | None = None,
    ) -> EscMode:
        """Process one 1 ms cycle of guest command/flag inputs and return current mode.

        A command is fresh iff guest_seq is not None and differs from the last
        sequence seen by the ESC. In DISARMED/LANDED (and in SAFE when entered
        via guest_safe_state_req or esc_cmd_stale), the consecutive fresh-valid
        counter resets on an invalid fresh command, safe_state_req, or a silence
        gap exceeding arm_gap_ns. In GUEST, missed_frames counts host steps on
        which the guest command was overdue (stale for at least cmd_period_ns),
        and stale_safe_ns (when enabled) enters SAFE independently once
        sim-time command silence reaches the threshold.
        """
        mono = clock_ns() if t_mono_ns is None else t_mono_ns

        is_fresh = (
            motors is not None
            and guest_seq is not None
            and guest_seq != self._last_seen_seq
        )
        safe_req_rising = safe_state_req and not self._prev_safe_req
        self._prev_safe_req = safe_state_req

        # Guest safe_state_req enters SAFE (tier 2) only from GUEST; in DISARMED or LANDED
        # the drone is already safe on the ground with zero motors, so log TRIGGER_IGNORED.
        if safe_state_req and self.mode == EscMode.GUEST:
            if is_fresh and guest_seq is not None:
                self._last_seen_seq = guest_seq
            self._transition(
                EscMode.SAFE,
                reason="guest_safe_state_req",
                sim_time_ns=sim_time_ns,
                fault_id=None,
                tier=2,
                t_mono_ns=mono,
            )
            return self.mode

        if safe_req_rising and self.mode in (EscMode.DISARMED, EscMode.LANDED):
            self._emit(
                {
                    "t_mono_ns": mono,
                    "sim_time_ns": sim_time_ns,
                    "src": "esc",
                    "event": "TRIGGER_IGNORED",
                    "mode": str(self.mode),
                    "reason": "guest_safe_state_req",
                    "fault_id": None,
                    "tier": 2,
                }
            )

        if self.mode == EscMode.SAFE:
            if self._safe_reason not in HANDBACK_SAFE_REASONS:
                # Fresh guest commands are ignored after a tier-3 (or non-handback) SAFE entry.
                if is_fresh and guest_seq is not None:
                    self._last_seen_seq = guest_seq
                return self.mode

            # In-air hand-back after guest_safe_state_req or esc_cmd_stale (HANG-01 / THRESH-02).
            fresh_valid_safe = False
            if is_fresh:
                assert motors is not None and guest_seq is not None
                self._last_seen_seq = guest_seq
                if is_valid_motors(motors):
                    fresh_valid_safe = True
                else:
                    self.unsafe_cmds += 1
                    self._emit(
                        {
                            "t_mono_ns": mono,
                            "sim_time_ns": sim_time_ns,
                            "src": "esc",
                            "event": "UNSAFE_CMD",
                            "fault_id": None,
                            "tier": None,
                            "guest_seq": guest_seq,
                            "mode": str(self.mode),
                        }
                    )

            if (
                self._consec_fresh_valid > 0
                and self._last_fresh_valid_sim_ns is not None
                and sim_time_ns - self._last_fresh_valid_sim_ns > self.arm_gap_ns
            ):
                self._consec_fresh_valid = 0
                self._last_fresh_valid_sim_ns = None

            if fresh_valid_safe and not safe_state_req:
                assert motors is not None
                self._consec_fresh_valid += 1
                self._last_fresh_valid_sim_ns = sim_time_ns
                tilt_ok = (
                    tilt_deg is not None
                    and math.isfinite(tilt_deg)
                    and tilt_deg < HANDBACK_MAX_TILT_DEG
                )
                if self._consec_fresh_valid >= HANDBACK_FRESH_N and tilt_ok:
                    self.fresh_cmds += 1
                    self._last_valid_motors = (
                        float(motors[0]),
                        float(motors[1]),
                        float(motors[2]),
                        float(motors[3]),
                    )
                    self._last_fresh_sim_ns = sim_time_ns
                    self._stale_ns = 0
                    self._transition(
                        EscMode.GUEST,
                        reason="handback_in_air",
                        sim_time_ns=sim_time_ns,
                        fault_id=None,
                        tier=None,
                        t_mono_ns=mono,
                    )
            elif is_fresh or safe_state_req:
                self._consec_fresh_valid = 0
                self._last_fresh_valid_sim_ns = None

            return self.mode

        fresh_valid = False
        if is_fresh:
            assert motors is not None and guest_seq is not None
            self._last_seen_seq = guest_seq
            if is_valid_motors(motors):
                fresh_valid = True
            else:
                self.unsafe_cmds += 1
                self._emit(
                    {
                        "t_mono_ns": mono,
                        "sim_time_ns": sim_time_ns,
                        "src": "esc",
                        "event": "UNSAFE_CMD",
                        "fault_id": None,
                        "tier": None,
                        "guest_seq": guest_seq,
                        "mode": str(self.mode),
                    }
                )

        if self.mode in (EscMode.DISARMED, EscMode.LANDED):
            if (
                self._consec_fresh_valid > 0
                and self._last_fresh_valid_sim_ns is not None
                and sim_time_ns - self._last_fresh_valid_sim_ns > self.arm_gap_ns
            ):
                self._consec_fresh_valid = 0
                self._last_fresh_valid_sim_ns = None

            if fresh_valid and not safe_state_req:
                assert motors is not None
                self.fresh_cmds += 1
                self._last_valid_motors = (
                    float(motors[0]),
                    float(motors[1]),
                    float(motors[2]),
                    float(motors[3]),
                )
                self._consec_fresh_valid += 1
                self._last_fresh_valid_sim_ns = sim_time_ns
                target_n = ARM_FRESH_N if self.mode == EscMode.DISARMED else REARM_FRESH_N
                reason = (
                    "armed_fresh_cmds"
                    if self.mode == EscMode.DISARMED
                    else "rearmed_fresh_cmds"
                )
                if self._consec_fresh_valid >= target_n:
                    self._last_fresh_sim_ns = sim_time_ns
                    self._stale_ns = 0
                    self._transition(
                        EscMode.GUEST,
                        reason=reason,
                        sim_time_ns=sim_time_ns,
                        t_mono_ns=mono,
                    )
            elif is_fresh or safe_state_req:
                self._consec_fresh_valid = 0
                self._last_fresh_valid_sim_ns = None
            return self.mode

        # Mode is GUEST.
        if fresh_valid:
            assert motors is not None
            self.fresh_cmds += 1
            self._last_valid_motors = (
                float(motors[0]),
                float(motors[1]),
                float(motors[2]),
                float(motors[3]),
            )
            self._last_fresh_sim_ns = sim_time_ns
            self._stale_ns = 0
        else:
            if self._last_fresh_sim_ns is None:
                self._last_fresh_sim_ns = sim_time_ns
            self._stale_ns = max(0, sim_time_ns - self._last_fresh_sim_ns)
            if self._stale_ns > self._max_stale_ns:
                self._max_stale_ns = self._stale_ns
            if self._stale_ns >= self.cmd_period_ns:
                self.missed_frames += 1
            if self.stale_safe_ns is not None and self._stale_ns >= self.stale_safe_ns:
                self.stale_safe_entries += 1
                self._transition(
                    EscMode.SAFE,
                    reason="esc_cmd_stale",
                    sim_time_ns=sim_time_ns,
                    fault_id=None,
                    tier=None,
                    t_mono_ns=mono,
                )

        return self.mode

    def stats(self) -> dict[str, Any]:
        """Return a snapshot dictionary of ESC counters and current mode."""
        return {
            "mode": str(self.mode),
            "fresh_cmds": self.fresh_cmds,
            "missed_frames": self.missed_frames,
            "stale_ms": round(self.stale_ns / 1_000_000.0, 6),
            "max_stale_ms": self.max_stale_ms,
            "unsafe_cmds": self.unsafe_cmds,
            "safe_entries": self.safe_entries,
            "stale_safe_entries": self.stale_safe_entries,
            "handbacks": self.handbacks,
            "rearms": self.rearms,
            "cmd_period_ms": round(self.cmd_period_ns / 1_000_000.0, 6),
            "arm_gap_ms": round(self.arm_gap_ns / 1_000_000.0, 6),
            "stale_safe_ms": (
                None
                if self.stale_safe_ns is None
                else round(self.stale_safe_ns / 1_000_000.0, 6)
            ),
        }
