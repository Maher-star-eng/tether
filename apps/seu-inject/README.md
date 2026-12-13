# apps/seu-inject

`seu-inject` is TETHER's QNX 8.0 fault sender for `flightctl` and whole-system stall injector for tier-3 watchdog tests.

## One-shot mode

In `once` mode, `seu-inject` opens the `flightctl` QNX name endpoint (`name_open`, default `tether_flightctl`), sends a single 24-byte `struct tether_fault_msg` (`include/tether_fault.h`) via `MsgSend`, closes the connection, and prints one structured JSON Lines event on `stdout` reporting the reply.

`seu-inject` does not validate fault-specific `arg`/`arg2` ranges itself: `flightctl` owns validation (`fc_fault_validate`), so tests can intentionally send out-of-range values to confirm `EINVAL` is returned. For `crash`, `flightctl` replies `EOK` before raising `SIGSEGV`, so `"ok":true` is expected.

### Usage

```
seu-inject once -f crash|hang|overrun|creep-overrun|seu -i FAULT_ID [-a ARG] [-b ARG2] [-n NAME]
```

| Option | Default | Meaning |
|---|---|---|
| `-f KIND` | required | Fault kind: `crash` (1), `hang` (2), `overrun` (3), `seu` (4), or `creep-overrun` (5). |
| `-i FAULT_ID` | required | Non-zero decimal `uint64` fault identifier carried into `flightctl` events. |
| `-a ARG` | `0` | Decimal `uint32` primary argument (`overrun`: duration in ms; `creep-overrun`: ramp time in ms, `100..10000`; `seu`: bit index; `crash`/`hang`: `0`). |
| `-b ARG2` | `0` | Decimal `uint32` secondary argument (`overrun`: extra CPU µs per pass; `creep-overrun`: its peak; others: `0`). |
| `-n NAME` | `tether_flightctl` | QNX `name_open` endpoint name. |

### Output line

On both success and `name_open`/`MsgSend` failure, `seu-inject` prints exactly one JSON line to `stdout`:

```json
{"t_mono_ns":N,"src":"seu-inject","event":"FAULT_SENT","fault_id":F,"tier":null,"fault":"crash","fault_code":1,"arg":A,"arg2":B,"ok":true,"errno":0}
```

- `t_mono_ns`: `CLOCK_MONOTONIC` timestamp in nanoseconds taken just before `MsgSend` (or on `name_open` failure).
- `ok`: `true` if `MsgSend` returned `0`, otherwise `false`.
- `errno`: `0` on success, or the `errno` returned by `name_open` or `MsgSend` on failure (for example `ENOENT`, `EINVAL`, `EBUSY`, `ENOSYS`, `ESRCH`).

### Exit codes

- `0`: fault message accepted (`MsgSend` returned `0`, `"ok":true`).
- `1`: `name_open` or `MsgSend` failed (`"ok":false`, JSON line still printed to `stdout`).
- `2`: missing or invalid command-line options (usage printed to `stderr`, no JSON line).

## Stall mode (STALL-01)

In `stall` mode, `seu-inject` stalls the whole QNX guest from inside so the hardware watchdog bites on the running virtual clock.

**Why inside the guest:** QEMU's `i6300esb` timer runs on `QEMU_CLOCK_VIRTUAL` (`hw/watchdog/wdt_i6300esb.c` lines 137 and 445). A QMP `stop` freezes that clock, so the watchdog never bites. `SIGSTOP` on the QEMU process makes the bite fire on resume, not on time. A real whole-system stall has to happen inside the guest: busy threads at the top priority on every CPU starve the kicker while the virtual clock keeps running.

`stall` must run as `root` (`geteuid() == 0`). It opens the event device (`PATH`, default `/dev/tether0`, non-fatal if absent), writes a `STALL_BEGIN` event via `devctl(TETHER_EVENT)` and `stdout` so the host sees it before starvation begins, then spawns `NCPU` `SCHED_FIFO` threads at priority `PRIO` pinned one per CPU (`0..NCPU-1`). Each thread spins on `CLOCK_MONOTONIC` for `MS` milliseconds with no sleep, yield, or heap allocation, then exits. The main thread does not raise its own priority or spin; it joins the worker threads and writes `STALL_END`.

**Expected result:** with the default 1 s watchdog and a stall duration longer than the timeout (for example `-d 3000`), the QMP `WATCHDOG` event arrives about 1 s after `STALL_BEGIN` and QEMU resets the VM before `-d` ends (`STALL_END` is normally only seen for short stalls or when the watchdog is unarmed). The verification rule is `STALL-01` in `docs/decisions.md`.

### Usage

```
seu-inject stall -d MS [-i FAULT_ID] [-p PRIO] [-c NCPU] [-e PATH]
```

| Option | Default | Meaning |
|---|---|---|
| `-d MS` | required | Spin duration per thread in milliseconds (`1..10000`, `CLOCK_MONOTONIC`). |
| `-i FAULT_ID` | `0` | Decimal `uint64` fault identifier carried in `STALL_BEGIN`/`STALL_END` (`0` = none, printed as `null`). |
| `-p PRIO` | `sched_get_priority_max(SCHED_FIFO)` | `SCHED_FIFO` priority for the busy threads (`1..sched_get_priority_max(SCHED_FIFO)`). |
| `-c NCPU` | `_syspage_ptr->num_cpu` | Number of pinned busy threads, one per CPU `0..NCPU-1` (`1.._syspage_ptr->num_cpu`). |
| `-e PATH` | `/dev/tether0` | Event device opened `O_RDWR` for `devctl(TETHER_EVENT)`. If it cannot be opened, events go to `stdout` only. |

### Output lines

Each event is written via `devctl(TETHER_EVENT)` to `PATH` (when open) and printed to `stdout` with `fflush`:

```json
{"t_mono_ns":N,"src":"seu-inject","event":"STALL_BEGIN","fault_id":F,"tier":3,"duration_ms":D,"prio":P,"ncpu":C}
{"t_mono_ns":N,"src":"seu-inject","event":"STALL_END","fault_id":F,"tier":3,"spun_ms":M,"ok":true,"errno":0}
```

- `t_mono_ns`: guest `CLOCK_MONOTONIC` timestamp in nanoseconds taken just before emitting each event.
- `fault_id`: decimal `uint64` when `-i` is non-zero, or `null` when `-i` is `0`/omitted.
- `tier`: always `3`.
- `spun_ms`: longest spin duration (in ms) completed by any worker thread.
- `ok`: `true` if every requested thread pinned and completed its spin, otherwise `false`.
- `errno`: `0` on success, or the first error number from thread setup, creation, pinning, or `clock_gettime`.

### Exit codes

- `0`: every worker thread pinned and spun to completion (`"ok":true`; only reached if the watchdog did not bite first).
- `1`: thread setup, `pthread_create`, CPU pinning, or `clock_gettime` failed (`STALL_END` printed with `"ok":false`), or `sched_get_priority_max(SCHED_FIFO)` failed.
- `2`: not running as root (`geteuid() != 0`), or missing/invalid command-line options (usage printed to `stderr`, no JSON lines).

## Creep faults (SOFIE-04): faults that build up

The other fault classes start in one step, so nothing can warn of them. These two degrade first.

- `once -f creep-overrun -a RAMP_MS -b PEAK_US`: the controller's extra CPU work per pass rises linearly from 0 to `PEAK_US` over `RAMP_MS`, stays there for 3 s (`TETHER_CREEP_HOLD_MS`), then stops.
- `creep-stall -r RAMP_MS -d HOLD_MS [-i FAULT_ID] [-p PRIO_BELOW] [-c NCPU] [-e PATH]`: one pinned thread per CPU is busy for a share of every 10 ms that rises from 0 to all of it over `RAMP_MS`. It runs at `PRIO_BELOW` (default 39, just under `flightctl`) until that share reaches one half and at the maximum priority from then on, then spins for `HOLD_MS` as `stall` does, so the watchdog bites. It writes the same `STALL_BEGIN` (plus `ramp_ms`) and `STALL_END` lines.

## Build

On the Linux/WSL2 host with QNX SDP 8.0 installed:

```bash
source ~/qnx800/qnxsdp-env.sh
make -C apps/seu-inject
```

## Not implemented yet

The CRaTER-rate schedule mode (YAML configuration + RNG seed, public LRO/CRaTER event rates, using a standard threshold detector only) is not written yet.
