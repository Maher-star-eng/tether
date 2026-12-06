# apps/kicker

`kicker` is TETHER's QNX 8.0 health-gated watchdog kicker. It is a separate process that owns `/dev/wdt0` (`wdt-i6300esb`) and kicks the Intel 6300ESB hardware watchdog **only while `flightctl` is healthy**.

When `flightctl` hangs or overruns its CPU budget (`docs/decisions.md` `HANG-01`), `kicker` raises `safe_state_req` on `/dev/tether0` (so the host ESC immediately enters safe descent instead of holding a frozen command), sends `SIGKILL` to `flightctl` (so HAM restarts it), and keeps kicking through a bounded grace window. If no restarted controller comes back healthy within the grace window — or if too many recoveries happen within the sliding window — `kicker` enters `KC_STOPPED`, stops kicking permanently, and lets the hardware watchdog bite (tier 3).

All decision logic lives in the portable C11 state machine (`kicker_core.h` / `kicker_core.c`) driven purely by `uint64_t` nanosecond timestamps on `kicker`'s own `CLOCK_MONOTONIC` (`docs/decisions.md` `CLOCK-01`). `kicker_qnx.c` is the QNX 8.0 process wrapper.

> **Provisional thresholds:** All default timeout and window values below are provisional until `docs/decisions.md` `THRESH-02` measures them in real QNX kicker + HAM runs (in particular, the grace window target is `restart p99 + 129 ms`).

## State machine

| State | Watchdog | Transitions & rules |
|---|---|---|
| `KC_WAIT_CTL` | Disarmed, no kicks | Wait for a controller hello (`include/tether_kicker.h`) followed by a healthy beat (`budget_blown == 0`; `data_stale` is still healthy). On the first healthy beat: arm `/dev/wdt0` (`WDT_SET_TIMEOUT` half/half + `WDT_ENABLE`, event `WDT_ARM_REQ` / `WDT_ARMED`) and move to `KC_HEALTHY`. Ticks do nothing. |
| `KC_HEALTHY` | Armed, kicked on tick | On tick: if `now - last_beat_ns > beat_timeout_ns` → trigger `HANG` (tier 2); else if latest beat has `budget_blown` → trigger `OVERRUN` (tier 2); else `KICK`. A `HANG`/`OVERRUN` trigger raises `safe_state_req`, `SIGKILL`s the current controller, records the recovery timestamp, and enters `KC_GRACE` (still kicking on the trigger tick) — or `KC_STOPPED` (no kick, `KICKS_WITHHELD` tier 3, reason `too_many_recoveries`) if more than `max_recoveries` triggers occurred within `recovery_window_ns`. On disconnect of the current controller → `KC_GRACE` with reason `DEATH` (`CTL_DIED`, tier 1) without raising `safe_state_req` yet (same recovery-limit rule). |
| `KC_GRACE` | Armed, kicked up to `t0 + grace_ns` | On tick: if a **new** controller (registered after entering `KC_GRACE`) has an uninterrupted streak of healthy beats lasting at least `healthy_hold_ns` with its latest beat `<= beat_timeout_ns` old → clear `safe_state_req` only if raised in this run, emit `RECOVERED` (tier of original trigger), `KICK`, and return to `KC_HEALTHY`. Otherwise, if reason is `DEATH`, the flag is not raised yet, and `now - t0 >= flag_after_death_ns` → raise `safe_state_req`. If `now - t0 <= grace_ns` → `KICK`; else → `KC_STOPPED` (`KICKS_WITHHELD` tier 3, reason `grace_expired`, no kick). An unhealthy beat restarts the new controller's healthy streak; a disconnect of the new controller keeps `KC_GRACE` running with the same `t0`. |
| `KC_STOPPED` | Armed, never kicked again | Terminal state until VM reboot. Every input returns no kick and never leaves `KC_STOPPED`. |

All elapsed-time calculations treat `now < stored_time` as `0` elapsed so backwards clock steps never cause false triggers.

## Command-line options

All numeric arguments are decimal; out-of-range or invalid combinations print usage and exit with status `2`.

| Option | Default | Range / rule | Meaning |
|---|---|---|---|
| `-w PATH` | `/dev/wdt0` | non-empty | Watchdog device path (`wdt-i6300esb`). |
| `-d PATH` | `/dev/tether0` | non-empty | Bridge device path (`devp-ivshmem`). |
| `-n NAME` | `tether_kicker` | non-empty, no JSON quotes/newlines | `name_attach()` endpoint name. |
| `-p MS` | `50` | `10..250` | Kick timer period in ms. |
| `-T MS` | `1000` | `200..10000` | Watchdog total timeout in ms (split equally into `stage1_us` and `stage2_us` for `WDT_SET_TIMEOUT`). |
| `-b MS` | `300` | `1..60000` | Beat timeout in ms before `HANG` (provisional, `THRESH-02`). |
| `-G MS` | `286` | `1..60000` | Recovery grace window in ms: p99 of kill → `RECOVERED` in the counted KH-01 run (156.9 ms, n = 7, guest clock, QEMU/KVM nested in WSL2) + 129 ms (`THRESH-02a`). |
| `-o MS` | `100` | `0..60000` | Healthy hold duration in ms required before clearing `safe_state_req` (provisional). |
| `-f MS` | `300` | `0..60000` | Delay in ms after `DEATH` before raising `safe_state_req` if still unrecovered (provisional). |
| `-m N` | `3` | `0..64` | Maximum recoveries allowed within `-M` seconds before `too_many_recoveries`. |
| `-M SEC` | `10` | `1..86400` | Sliding recovery-limit window in seconds. |
| `-P PRIO` | `45` | `1..255` | `SCHED_FIFO` priority for the main thread and kick timer pulse. |
| `-u UID` | required (unless `-X`) | `1..UINT32_MAX` | Non-root UID to drop to via `setuid()`. |
| `-g GID` | required (unless `-X`) | `0..UINT32_MAX` | GID to drop to via `setgid()`. |
| `-X` | off | tests only | Stay root instead of dropping UID/GID (cannot be combined with `-u`/`-g`). |
| `-c UID` | any | `0..UINT32_MAX` | Optional: accept `hello` only from clients with this effective UID (others get `EPERM` + `CTL_REJECTED`). |
| `-v` | off | — | Verbose diagnostics to `stderr`. |

## Start-up order & privileges

1. Open `/dev/wdt0` (`O_RDWR`) and read `WDT_GET_BOOT_CAUSE`.
2. Open `/dev/tether0` (`O_RDWR`), emit `BOOT_CAUSE`, then clear `safe_state_req` once and emit `SAFE_REQ_INIT` (`was` is `null`: no devctl reads the flags word; `ok`, `errno`; a failed write is logged and not fatal). The kicker is the flag's only writer and the shared memory survives a VM reset, so a flag left by an earlier boot (tier 3 sets it, nothing clears it) would keep the ESC from re-arming (KH-01). After this it only clears a flag it raised in this run. The ESC stays safe regardless: after a tier-3 reason it lands first and re-arms only on the ground.
3. Attach IPC endpoint with `name_attach(NULL, name, 0)`.
4. Create a periodic `CLOCK_MONOTONIC` timer delivering a tick pulse at priority `-P`.
5. Set main thread scheduling to `SCHED_FIFO` at priority `-P`.
6. Lock privileges with `procmgr_ability()` and drop to `-g`/`-u` (unless `-X`):
   - **What it keeps:** **only `PROCMGR_AID_SIGNAL`** (allowed and locked for non-root, so `kicker` can `SIGKILL` a hung `flightctl` running under a different UID).
   - **What it drops:** every other ability (`IO`, `MEM_PHYS`, `INTERRUPT`, `SPAWN`, `PRIORITY`, `PATHSPACE`, `SETUID`, `SETGID`, etc.) is denied and locked via `PROCMGR_AID_EOL`.
   - Self-checks `ThreadCtl(_NTO_TCTL_IO, 0)` expecting `EPERM` and emits `LEAST_PRIV`.
7. Emit `KICKER_START` with all active parameters.

## Why `kicker` never disables the watchdog

`kicker` never calls `WDT_DISABLE` and never sets the hardware `LOCK` bit — not on start-up, not on error, and **not on `SIGTERM`**. If `kicker` is stopped or crashes while the watchdog is armed, kicks stop and the Intel 6300ESB bites on purpose (tier 3 failover). On `SIGTERM`/`SIGINT`, `kicker` emits `EXIT` with its counters and exits `0` while leaving the watchdog armed.

## Events

Every event is emitted as a single-line JSON object (`<= 511` bytes, `t_mono_ns` on guest `CLOCK_MONOTONIC`, `src: "kicker"`, `fault_id: null`, `tier` integer or `null`) via `devctl(TETHER_EVENT)` to `/dev/tether0`, mirrored verbatim to `stdout`, and logged to `trace_logf(0x54, "%s", line)`:

- `BOOT_CAUSE` (`cause`: `"WATCHDOG"`/`"NORMAL"`, `raw`) — drives the dashboard's "last reset" indicator
- `LEAST_PRIV` (`ok`, `io_errno`)
- `KICKER_START` (all active parameters)
- `CTL_REGISTERED` (`pid`, `scoid`) / `CTL_REJECTED` (`pid`, `scoid`, `euid`, `expected_uid`)
- `WDT_ARMED` (`ok`, `armed`, `stage1_ns`, `stage2_ns`, errnos) / `WDT_ARM_REQ` (`pid`)
- `SAFE_REQ_INIT` (`was`: `null`, `ok`, `errno`; once, at start-up) / `SAFE_REQ_SET` (`ok`, `errno`) / `SAFE_REQ_CLEARED` (`ok`, `errno`)
- `CTL_KILL_REQ` (`pid`, `ok`, `errno`)
- `HANG` (`tier: 2`, `pid`, `beat_age_ms`)
- `OVERRUN` (`tier: 2`, `pid`, `cpu_permille`)
- `CTL_DIED` (`tier: 1`, `pid`, `scoid`)
- `RECOVERED` (`tier: 1|2`, `pid`, `trigger`, `recovery_ms`)
- `KICKS_WITHHELD` (`tier: 3`, `reason`: `"grace_expired"`/`"too_many_recoveries"`, `trigger`, optional `recoveries`)
- `KICK_ERROR` (`errno`, emitted once per errno change)
- `EXIT` (`state`, `kicks`, `triggers_hang`, `triggers_overrun`, `deaths`, `recoveries_ok`, `beats`, `beats_ignored`, `events_dropped`)

## Build and test

Build the QNX 8.0 binary (on Linux/WSL2 with QNX SDP 8.0 sourced):

```bash
source ~/qnx800/qnxsdp-env.sh
make -C apps/kicker
```

Build and run the host unit tests (compiles `kicker_core.c` with `-std=c11 -Wall -Wextra -Werror -Wconversion`):

```bash
make -C apps/kicker/test check
```
