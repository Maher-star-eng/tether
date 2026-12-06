<!-- Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 -->
# host/sim

MuJoCo 1 kHz quadrotor plant, ctypes binding to the portable C11 hover controller
(`apps/flightctl/hover_ctl.c`), ESC safe-state gate, independent safe-descent controller,
and shared-memory host bridge (`docs/TETHER_PLAN.md` B6–B9).

## Plant and Hover Controller

- `quad.xml` — 1.0 kg symmetric X-frame quadrotor (`timestep="0.001"`, 20 ms filtered site actuators).
- `plant.py` — `QuadPlant` wrapper returning `host/bridge/abi.py` `State` frames and scheduling wrenches.
- `hover_c.py` — compiles `apps/flightctl/hover_ctl.c` into a shared library and wraps it via `ctypes`.
- `run_hover.py` — standalone scenario runner (`--view`, `--push-n`, `--push-every`, `--json`).

## Host Safety Loop (ESC, Safe Descent, and Bridge)

- `esc.py` — pure-Python ESC command gate (`DISARMED -> GUEST -> SAFE -> LANDED -> GUEST`, plus
  in-air hand-back `SAFE -> GUEST`):
  arms after 50 fresh valid commands (`ARM_FRESH_N`: 50 ms at 1 kHz, 100 ms at 500 Hz), holds last
  valid command across missed frames, rejects out-of-range/`NaN`/`inf` motor commands, enters `SAFE`
  immediately from `GUEST` on QMP `WATCHDOG`, host fake-watchdog expiry, guest `FLAG_SAFE_STATE_REQ`,
  or its own command-staleness timeout (ignoring triggers with a `TRIGGER_IGNORED` log when already
  safe on the ground in `DISARMED` or `LANDED`), and re-arms from `LANDED` only after 200 fresh valid
  commands (`REARM_FRESH_N`: 200 ms at 1 kHz, 400 ms at 500 Hz) with `FLAG_SAFE_STATE_REQ` clear.
  - **Command-period rule (GATE-01):** `EscModel(cmd_period_ns=1_000_000, arm_gap_ns=None, stale_safe_ns=None)`
    supports guest control rates below the 1 kHz physics loop. `arm_gap_ns` defaults to
    `cmd_period_ns * 3 // 2` (1.5 ms at 1 kHz); in `DISARMED`, `LANDED`, and hand-back-eligible
    `SAFE`, the consecutive counter resets on an invalid fresh command, `safe_state_req`, or a
    silence gap exceeding `arm_gap_ns`. In `GUEST`, `missed_frames` counts host steps on which the
    guest command was overdue (`stale_ns >= cmd_period_ns`).
  - **Command-staleness timeout (HANG-01 (b), THRESH-02 — provisional):** when `stale_safe_ns` is
    enabled (non-zero; `None` / `0` = off in `EscModel`, default `300 ms` in `sim_bridge.py`, must
    stay `< 500 ms`), sim-time silence in `GUEST` of at least `stale_safe_ns` transitions to `SAFE`
    with `reason="esc_cmd_stale"` (`tier=null`, `fault_id=null`) independently of QNX and increments
    `stale_safe_entries` (reported in `stats()` alongside `stale_safe_ms`). Because staleness uses
    `sim_time_ns`, a whole-host pause does not count as guest silence.
  - **In-air hand-back rule (HANG-01 (c), THRESH-02 — provisional):** when `SAFE` was entered via
    `guest_safe_state_req` or `esc_cmd_stale` (never after a tier-3 watchdog trigger), the ESC counts
    fresh valid commands using the `arm_gap_ns` gap rule while `SafeDescent` continues to fly. Once
    the count reaches `HANDBACK_FRESH_N` (`100` commands: 100 ms at 1 kHz, 200 ms at 500 Hz) with
    `safe_state_req` clear and `tilt_deg` below `HANDBACK_MAX_TILT_DEG` (`20.0°`), the ESC returns to
    `GUEST` in the air (`reason="handback_in_air"`, `handbacks` counter) and resets staleness. If a
    tier-3 watchdog (`qmp_watchdog` or `fake-wdt`) arrives while already `SAFE` for a non-tier-3
    reason, `trigger_safe()` upgrades the `SAFE` reason, emits `SAFE_UPGRADED`, and disables in-air
    hand-back so the drone completes the descent to `LANDED` and uses the ground `REARM_FRESH_N`
    rule. All ESC-04 values (`300 ms` timeout, `HANDBACK_FRESH_N=100`, `HANDBACK_MAX_TILT_DEG=20.0`)
    are provisional pending measurement (`docs/decisions.md` THRESH-02).
- `safe_descent.py` — `SafeDescent` controller using its own `HoverController` instance: keeps motors
  at zero if engaged while already in floor contact, otherwise holds `(x, y, yaw, z_engage)` for
  `0.3 s` (`LEVEL`), ramps altitude down at `0.4 m/s` (`DESCEND`), records first floor contact
  (`sim_time_s`, `vz_mps`, `tilt_deg`, `crashed`), cuts motors immediately on inverted/high-tilt
  impact (`tilt > 60 deg`), and disarms after `0.2 s` of settled floor contact.
- `sim_bridge.py` — 1 kHz host loop linking `QuadPlant`, seqlocked shared memory (`abi.Bridge`),
  `EscModel`, `SafeDescent`, non-blocking `QmpClient` polling, guest event-ring drain, `--fake-wdt-ms`
  host emulation, and `--view` (with `--guest-delay` pre-takeoff hold and live `Handle.set_texts`
  status overlay).
  - **`--publish-every N` (default `1`):** publishes a state frame into shared memory every `N`
    physics steps while physics, pacing, ESC, QMP, event-ring drain, trajectory recording, and
    `STATS` continue at 1 kHz (use `--publish-every 2` for a 500 Hz QNX guest, `docs/decisions.md`
    GATE-01). The host never waits for the guest. `metrics()` reports `publish_every` and
    `publish_hz`.
  - **`--arm-gap-ms MS` (default `None`):** overrides the ESC's `arm_gap_ns` threshold. When omitted,
    uses the ESC default (1.5 ms) at `--publish-every 1`, and `3 * cmd_period_ns` (6 ms at 500 Hz)
    otherwise to tolerate VM answer jitter (`docs/decisions.md` DEVP-01).
  - **`--esc-stale-ms MS` (default `300`, `0` = off; provisional, `docs/decisions.md` HANG-01 /
    THRESH-02):** ESC's own command-staleness timeout in ms of sim time before entering `SAFE`
    (`esc_cmd_stale`) independently of QNX. Negative values and values `>= 500` are rejected (HANG-01
    requires under 0.5 s). Runs inside `esc.step()` (step 2) before `--fake-wdt-ms` (step 4), so
    pass `--esc-stale-ms 0` when testing `--fake-wdt-ms` with a stall. Reported in `metrics()`,
    `STATS`, and `--step-trace` headers as `esc_stale_ms` (`null` when off), along with
    `stale_safe_entries` and `handbacks`.
  - **Guest event-ring drain (`docs/decisions.md` BRIDGE-04, CLOCK-01):** on every physics step,
    `SimBridge` drains `Bridge.read_events()` into the JSONL log and `self.events`, counting
    `evring_records`, `evring_resyncs`, and `evring_bad_json` (in both `STATS` and `metrics()`).
    Non-JSON lines become `{"event": "GUEST_TEXT", "text": ...}` and ring corruption logs
    `EVRING_RESYNC`. Following CLOCK-01, guest and host clocks are never mixed:
    - `t_mono_ns` — host monotonic clock at read time (always overwritten by host);
    - `t_guest_ns` — guest's original `t_mono_ns` (guest clock, or `null` if absent/non-int);
    - `t_guest_host_ns` — guest timestamp converted to the host clock via `sync.guest_mono_ns`
      (`h_s + (t_guest_ns - g_s)` when `g_s > 0` and `|t_guest_ns - g_s| <= 1 s`, else `null`);
    - `via` (`"evring"`) and `sim_time_ns` are always set by the host; `src` defaults to `"guest"`;
      `fault_id` and `tier` default to `null`.
- `fake_flightctl.py` — separate-process Python+C guest stand-in for testing without QEMU (`--stall-at`,
  `--stall-for`, `--nan-at`, `--nan-for`, `--safe-req-at`, `--on-new-frame`, `--emit-events`):
  - `--on-new-frame` keeps the 1 ms wake loop but computes and writes a command only when `host_seq`
    changes, passing the elapsed `sim_time_ns` delta (when `0 < dt <= 0.05 s`, else `0.001 s`) to the
    controller (mirrors a 500 Hz data-driven QNX guest).
  - `--emit-events` writes a compact `START` JSON event to the shared-memory event ring on startup.

```bash
# Run unit and closed-loop bridge tests:
python3 -m unittest discover -s host/sim -p "test_*.py" -v

# Run standalone bridge + separate-process fake guest with emulated 300 ms watchdog
# (--esc-stale-ms 0 disables the ESC's own staleness check so fake-wdt triggers tier 3):
python3 host/sim/sim_bridge.py --fake-guest --esc-stale-ms 0 --fake-wdt-ms 300 --seconds 20 \
    --guest-args "--stall-at 5 --stall-for 7" --view

# Run 500 Hz QNX-like pacing with fake guest, ESC staleness timeout (300 ms), and in-air hand-back:
python3 host/sim/sim_bridge.py --publish-every 2 --fake-guest --seconds 10 \
    --guest-args "--on-new-frame --emit-events --stall-at 3.5 --stall-for 0.8"
```
