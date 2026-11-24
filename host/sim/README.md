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

- `esc.py` — pure-Python ESC command gate (`DISARMED -> GUEST -> SAFE -> LANDED -> GUEST`):
  arms after 50 consecutive fresh valid commands, holds last valid command across missed frames,
  rejects out-of-range/`NaN`/`inf` motor commands, enters `SAFE` immediately from `GUEST` on QMP
  `WATCHDOG`, host fake-watchdog expiry, or guest `FLAG_SAFE_STATE_REQ` (ignoring triggers with a
  `TRIGGER_IGNORED` log when already safe on the ground in `DISARMED` or `LANDED`), and re-arms from
  `LANDED` only after 200 consecutive fresh valid commands with `FLAG_SAFE_STATE_REQ` clear.
- `safe_descent.py` — `SafeDescent` controller using its own `HoverController` instance: keeps motors
  at zero if engaged while already in floor contact, otherwise holds `(x, y, yaw, z_engage)` for
  `0.3 s` (`LEVEL`), ramps altitude down at `0.4 m/s` (`DESCEND`), records first floor contact
  (`sim_time_s`, `vz_mps`, `tilt_deg`, `crashed`), cuts motors immediately on inverted/high-tilt
  impact (`tilt > 60 deg`), and disarms after `0.2 s` of settled floor contact.
- `sim_bridge.py` — 1 kHz host loop linking `QuadPlant`, seqlocked shared memory (`abi.Bridge`),
  `EscModel`, `SafeDescent`, non-blocking `QmpClient` polling, `--fake-wdt-ms` host emulation, and
  `--view` (with `--guest-delay` pre-takeoff hold and live `Handle.set_texts` status overlay).
- `fake_flightctl.py` — separate-process Python+C guest stand-in for testing without QEMU (`--stall-at`,
  `--stall-for`, `--nan-at`, `--nan-for`, `--safe-req-at`).

```bash
# Run unit and closed-loop bridge tests:
python3 -m unittest discover -s host/sim -p "test_*.py" -v

# Run standalone bridge + separate-process fake guest with emulated 300 ms watchdog:
python3 host/sim/sim_bridge.py --fake-guest --fake-wdt-ms 300 --seconds 20 \
    --guest-args "--stall-at 5 --stall-for 7" --view
```
