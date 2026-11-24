<!-- Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 -->
# tools/ftti — Fault-Tolerant Time Interval (FTTI) Analysis

Derives physical Fault-Tolerant Time Interval (FTTI) bounds for the 1.0 kg MuJoCo quadrotor
(`host/sim/quad.xml`) to back the safety time budget (`FDTI + FRTI < FTTI`, `docs/TETHER_PLAN.md` C4).

All numbers produced by this tool are labelled `"MuJoCo sim on host (physics only; no QEMU/QNX timing)"`.

## Method

1. **Settled hover snapshot:** Settles the C11 hover controller (`apps/flightctl/hover_ctl.c`) at
   `(0, 0, --alt)` (default `1.0 m`) for `4.0 s`, then snapshots the full MuJoCo integration state
   via `mujoco.mj_getState(..., mjSTATE_INTEGRATION)` (including 20 ms ESC/motor filter activations)
   and restores it identically before each trial.
2. **Fault modes (`--modes`):**
   - `cut_all`: all 4 motor commands set to `0`.
   - `hold_last`: all 4 motor commands frozen at the settled hover command.
   - `motor0_dead`: motor 0 set to `0`, motors 1..3 frozen at the settled hover command.
3. **Disturbance sensitivity (`--wind-n F`, default `0.0`):**
   - Applies a constant world `+x` force of `F` newtons from fault time `t0` onward (cleared on every
     snapshot restore).
   - **Important:** `hold_last` numbers depend entirely on the assumed external disturbance/mismatch
     model. In an unperturbed symmetric model (`--wind-n 0`), four equal frozen hover commands balance
     gravity indefinitely with zero net torque; that `wind_n = 0` result is a symmetry baseline, **not**
     a claim that an open-loop `hold_last` fault has a multi-second FTTI in real flight. Always pair
     `hold_last` analysis with a disturbance (`--wind-n`, e.g. `1.0 N`) and treat `cut_all` /
     `motor0_dead` as the conservative bounds for worst-case FTTI budgeting.
4. **Open-loop excursion (`10 s` horizon):** Measures time from fault (`t0`) to tilt exceeding
   `15 / 30 / 60 / 90 deg`, horizontal drift exceeding `0.5 / 1.0 m`, and first quad-floor contact
   (`time_s`, `vz_mps`, `tilt_deg`).
5. **Safe-descent recovery sweep:** Sweeps takeover delay `d = 0, step, ... <= --sweep-max-s`,
   handing control at `t0 + d` to `host/sim/safe_descent.SafeDescent` (the exact controller used by
   `sim_bridge.py`). A trial succeeds iff no floor contact occurs before takeover, first contact has
   `|vz| <= 1.0 m/s` and `tilt <= 30 deg`, and `tilt < 45 deg` holds for `1.0 s` after contact.
   `FTTI(mode)` is the largest `d` such that every `d' <= d` succeeds.
   - When no trial fails, `ftti_s` equals `--sweep-max-s` and is only a **lower bound** (`first_failing_delay_s` is null).
   - `non_monotonic: true` means some delay after the first failure succeeds again (for example the drone tumbles and happens to come back upright). Budget against the first failure, never against a later success.
   - `motor0_dead` is a **command** fault: motor 0 is commanded to zero and the safe-descent takeover drives all four motors again. It is not a physically broken rotor, which a quadrotor cannot survive with this controller.

## Results (MuJoCo sim on the Windows host, 2026-11-24, 10 ms sweep, alt 1.0 m)

Files: `results/ftti-sim-wind0.json`, `results/ftti-sim-wind1n.json`. Physics only, with no QEMU or QNX timing in them.

| Fault at hover | Open loop | FTTI (last safe takeover delay) |
|---|---|---|
| `cut_all` | hits the floor at 0.46 s, 3.85 m/s, level | **0.31 s** (0.32 s lands too hard) |
| `motor0_dead` | tilt 30 deg at 0.11 s, 90 deg at 0.18 s; hits the floor at 0.50 s, tilted 80 deg | **0.14 s** (non-monotonic beyond) |
| `hold_last`, no wind | hovers for the full 10 s (symmetry baseline, not a claim) | ≥ 2.0 s (sweep limit) |
| `hold_last`, 1 N wind | drifts 0.5 m at 1.00 s and 1.0 m at 1.41 s; no tilt or floor contact | ≥ 2.0 s (sweep limit); the hazard is drift, not a crash |

## Usage

```bash
python3 tools/ftti/ftti.py --alt 1.0 --wind-n 1.0 --sweep-step-ms 10 --sweep-max-s 2.0 --json results/ftti.json
python3 -m unittest discover -s tools/ftti -p "test_*.py" -v
```
