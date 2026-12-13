# apps/flightctl

`flightctl` is TETHER's QNX 8.0 flight controller. It runs a data-driven 500 Hz hover control loop over `/dev/tether0` (`devp-ivshmem`) using the portable C11 geometric hover controller (`hover_ctl.c`) and portable decision logic (`flightctl_core.c`), under `SCHED_SPORADIC` (or `SCHED_FIFO`), with no heap allocation inside the control loop.

On every pass the control thread:

- checks its designated SEU state block (`struct fc_seu_block`) against start-up golden copies and fail-stops via `abort()` on corruption;
- waits for the next plant frame via `devctl(TETHER_WAIT_FRAME)`, computes motor commands via `hover_step()`, and publishes them via `devctl(TETHER_PUT_CMD)`;
- tracks data-stale episodes on timeouts or driver outages and tumbles a thread-CPU utilization window (`CLOCK_THREAD_CPUTIME_ID`);
- sends a packed 32-bit health beat pulse (`TETHER_PULSE_CODE_BEAT`, `include/tether_health.h`) to `tether_kicker` (`name_open`) on every pass, after completing a one-shot `struct tether_kicker_hello` (`include/tether_kicker.h`) handshake via `MsgSend` on each new connection or reconnect;
- sends a HAM heartbeat (`ham_heartbeat()`) at most every 100 ms when `-H` is enabled and HAM attached, withholding it while the CPU budget is blown;
- emits structured JSON Lines transition events (`{t_mono_ns, src, event, fault_id, tier, ...}`) to `/dev/tether0` (`TETHER_EVENT`) and `trace_logf(0x54, ...)`.

A separate `SCHED_FIFO` priority-20 receiver thread listens on `name_attach("tether_flightctl")` for fault-injection messages (`include/tether_fault.h`).

> **Note:** The default CPU-window (`-W 1000 -C 500`) and HAM (`-h 1000 -l 1 -m 2`) parameters follow `docs/decisions.md` `THRESH-02` (provisional until measured in kicker + HAM runs); `-M 32` is fixed by `docs/decisions.md` `SCHED-06`.

## Command-line options

Bad values print usage and exit with status `2`.

| Option | Default | Meaning |
|---|---|---|
| `-d PATH` | `/dev/tether0` | Bridge device path (`devp-ivshmem`). |
| `-r X,Y,Z` | `0,0,1` | Hover reference position in metres. |
| `-y DEG` | `0` | Hover reference yaw in degrees. |
| `-s sporadic\|fifo` | `sporadic` | Control-thread scheduling policy (`SCHED_SPORADIC` or `SCHED_FIFO`). |
| `-P PRIO` | `40` | Control-thread priority (`1..255`). |
| `-L LOWPRIO` | `10` | Sporadic low priority (`1..255`, must be `< PRIO`; ignored for `fifo`). |
| `-B BUDGET_US` | `500` | Sporadic initial budget in µs (must be `<= REPL_US`; ignored for `fifo`). |
| `-R REPL_US` | `2000` | Sporadic replenishment period in µs (ignored for `fifo`). |
| `-M MAXREPL` | `32` | Sporadic maximum pending replenishments (`1..1000`; ignored for `fifo`). QNX schedules one replenishment per blocking call; `4` ran out at 500 Hz and dropped the control thread to its low priority in 10.9 % of passes, whereas `32` gave 0 % (`docs/decisions.md` `SCHED-06`, `results/fc-sched-proof.json`). |
| `-t MS` | `20` | `TETHER_WAIT_FRAME` timeout in ms. |
| `-W MS` | `1000` | Tumbling CPU-budget window length in ms (`>= 1`; provisional `THRESH-02`: a 129 ms VM pause adds at most 13 % to a 1 s window). |
| `-C PERMILLE` | `500` | CPU-budget threshold in permille (`1..1000`; provisional `THRESH-02`). |
| `-H` | off | Attach to HAM via `ham_attach_self("flightctl", ...)` and register death-restart and heartbeat-backstop actions. |
| `-h MS` | `1000` | HAM heartbeat period in ms; values below `HAMHBEATMIN / 1e6` (1000 ms) are refused (`QNX-DOC-06`). |
| `-l N` | `1` | HAM `hpdl` (low missed-heartbeat threshold; refused if `hpdl > hpdh`; provisional). |
| `-m N` | `2` | HAM `hpdh` (high missed-heartbeat threshold; provisional). |
| `-K CMD` | `/system/bin/slay -s KILL flightctl` | Command executed by HAM on `CONDHBEATMISSEDHIGH` (backstop kill before restart; only used with `-H`). |
| `-k NAME` | `tether_kicker` | Kicker `name_open` endpoint. |
| `-u UID` | keep | Numeric UID to drop to via `setuid()` after start-up. |
| `-g GID` | keep | Numeric GID to drop to via `setgid()` after start-up. |
| `-F` | off | Emit a `FEATURES` event every 10 ms of `CLOCK_MONOTONIC` (predictor training data). |
| `-n SECONDS` | `0` | Exit cleanly after this many seconds (`0` = run forever). |
| `-v` | off | Also print every emitted JSON event line to `stderr`. |

## Start-up order

Start-up failures log `strerror` to `stderr` and exit `1` (except step 4 HAM setup, step 7 self-check outcome, and step 8 kicker connect):

1. Parse options; initialise `hover_default_params` with `FC_PLANT_*` defaults, `hover_init`, the designated `fc_seu_block`, and start-up golden copies of `ctl.p` and `ref`.
2. `open(PATH, O_RDWR)` on `/dev/tether0`.
3. `name_attach(NULL, "tether_flightctl", 0)` and start the fault thread (`SCHED_FIFO`, priority `20`, explicit scheduling attribute).
4. If `-H` (still root, before privilege drop): set up HAM self-attach, death-restart action, and missed-heartbeat backstop, and emit `HAM_SETUP` (non-fatal; see below).
5. Apply `pthread_setschedparam` (`SCHED_SPORADIC` or `SCHED_FIFO`) to the control thread.
6. Drop privileges. With `-u`, first (still root) grant the non-root domain `PROCMGR_AID_CONNECTION` and lock it: the kicker runs as another user, and without that right a non-root process cannot send its beat pulse to the kicker's channel (the pulse failed with `EPERM`, `KICKER_LOST` `errno` 1, every 125 ms; KH-01). It is the only right added, and it is locked. Then `setgid()` if `-g`, `setuid()` if `-u`, then `procmgr_ability(0, ...)` denying and locking (root and non-root) `PROCMGR_AID_IO`, `PROCMGR_AID_MEM_PHYS`, `PROCMGR_AID_INTERRUPT`, `PROCMGR_AID_SPAWN`, `PROCMGR_AID_SETUID`, `PROCMGR_AID_SETGID`, `PROCMGR_AID_PRIORITY`, and `PROCMGR_AID_PATHSPACE`.
7. Self-check least privilege (`ThreadCtl(_NTO_TCTL_IO, 0)` expecting `EPERM`, and `open("/dev/wdt0", O_RDWR)` expecting failure) and emit `LEAST_PRIV`. A failed check logs loudly to `stderr` but is not fatal.
8. Connect to the kicker (`name_open(kicker_name, 0)`) and send one `struct tether_kicker_hello` (`include/tether_kicker.h`) via `MsgSend` before any beat pulse. Connecting after step 6 ensures `kicker -c UID` sees `flightctl`'s dropped effective UID. If the endpoint is absent, emits `KICKER_WAIT` once; if `MsgSend` fails, emits `KICKER_HELLO_FAILED` and closes the connection; on success, emits `KICKER_CONNECTED` with `"hello":true`. Failure is non-fatal and retried at most every 100 ms from the control loop (each reconnect performs the same one-shot blocking `MsgSend` hello).
9. Emit `START` with PID, UID, scheduling parameters, CPU window, HAM settings, and hover reference.

## HAM setup and backstop (`-H`)

When `-H` is passed, `flightctl` configures QNX's High Availability Manager (`docs/decisions.md` `HANG-01`, `QNX-DOC-06`) while still root (so HAM restarts the process with the original UID and it can re-run start-up before dropping privileges again):

- **Minimum heartbeat interval (`HAMHBEATMIN`):** In SDP 8.0.6 `<ha/ham.h>`, `HAMHBEATMIN` is `1,000,000,000` ns (1 s), so HAM cannot detect a missed heartbeat faster than 1 s. Because of this QNX constraint, `kicker` is the primary hang detector (catching stalls in ~300 ms, raising `safe_state_req`, and sending `SIGKILL`), while HAM owns fast restart on death and a 1 s heartbeat backstop.
- **Attach and restart recovery:** Calls `ham_attach_self("flightctl", period_ns, hpdl, hpdh, 0)`. If that fails with `EEXIST` (the entity survived a restart), `flightctl` calls `ham_detach_name(0, "flightctl", 0)` once and retries `ham_attach_self()` so `ham_heartbeat()` stays active on the new PID.
- **Restart command line:** Built in a static 1024-byte buffer from `/proc/self/exefile` (falling back to `argv[0]` only if it starts with `/`) plus all original `argv[1..]` arguments, double-quoting any argument containing spaces/tabs. If no full path is available or the line exceeds 1024 bytes, `HAM_SETUP` logs `"ok":false` with `"why":"no_full_path"` or `"line_too_long"` and `flightctl` continues without the restart action.
- **Conditions and actions (all with `HREARMAFTERRESTART`):**
  1. `CONDDEATH` (`"death"`) → `ham_action_restart(..., "restart", line, HREARMAFTERRESTART)` — restarts `flightctl` on crash, `SEU_DETECTED` `abort()`, or `kicker`'s `SIGKILL`.
  2. `CONDHBEATMISSEDHIGH` (`"hb_missed"`) → `ham_action_execute(..., "kill", cmd, HREARMAFTERRESTART)` (default `-K "/system/bin/slay -s KILL flightctl"`) — **the backstop chain:** missed 1 s heartbeat → HAM executes kill → `flightctl` dies (`CONDDEATH`) → HAM restarts `flightctl`.
  - If a condition or action returns `EEXIST` across a restart, it is counted as present (`"exists"`).
- **Non-fatal and clean exit:** Any HAM setup failure logs a single `HAM_SETUP` event and `flightctl` keeps flying (with `kicker` as the primary hang path). On a clean exit (`SIGTERM`/`SIGINT` or `-n SECONDS`), `flightctl` calls `ham_detach_self()` so an intentional stop is not restarted.
- **Verification note:** HAM restart behaviour across real crashes, `SIGKILL`, and missed heartbeats (including `EEXIST` reattach) is verified on QNX in QEMU by `apps/kicker/test/run_kh_qemu.py` (`docs/decisions.md` `KH-01`). `slay` is at `/system/bin/slay` in the mkqnximage image, not in `/proc/boot`.

## Events

All events are single-line JSON objects (`<= 511` bytes, `src: "flightctl"`, `t_mono_ns` on guest `CLOCK_MONOTONIC`) sent via `devctl(TETHER_EVENT)` and mirrored to `trace_logf(0x54, "%s", line)`. Events are emitted only on state transitions (except `FEATURES` when `-F` is passed):

- `HAM_SETUP` (`ok`, optional `why`, `attach_errno`, `reattached`, `death_cond`, `restart_action`, `hb_cond`, `kill_action`, `errno`, `line_len`)
- `KICKER_WAIT` / `KICKER_HELLO_FAILED` (`errno`) / `KICKER_CONNECTED` (`hello`) / `KICKER_LOST` (`errno`)
- `LEAST_PRIV` (`io_errno`, `wdt_errno`, `ok`)
- `START` (`pid`, `uid`, `sched`, `prio`, `low_prio`, `budget_us`, `repl_us`, `max_repl`, `cpu_win_ms`, `cpu_thr`, `ham`, `ham_ms`, `hpdl`, `hpdh`, `ref`, `yaw_deg`)
- `HOST_RESTART` (`prev_frame`, `frame_no`)
- `BAD_STATE` (once per episode when state contains NaN/Inf or invalid quaternion)
- `DEVP_ERROR` (`errno`; once per episode while `/dev/tether0` is down)
- `DATA_STALE` / `DATA_RESUMED` (`stale_ms`)
- `BUDGET_BLOWN` / `BUDGET_OK` (`cpu_permille`; carries active overrun `fault_id` and `tier: 2` when caused by an overrun)
- `FAULT_RX` (`fault`, `arg`, `arg2`, `fault_id`)
- `FAULT_CRASH` (`fault_id`, `tier: 1`)
- `FAULT_HANG` (`fault_id`, `tier: 2`)
- `FAULT_OVERRUN_BEGIN` (`fault_id`, `tier: 2`, `dur_ms` or, for a creep, `ramp_ms`, and `cpu_us`) / `FAULT_OVERRUN_END` (`fault_id`, `tier: 2`)
- `SEU_FLIP` (`fault_id`, `bit`) / `SEU_DETECTED` (`fault_id`, `tier: 1`, `check`)
- `FEATURES` (every 10 ms when `-F`: `cpu_permille`, `passes`, `passes_at_low_prio`, `frames`, `timeouts`, `max_interarrival_us`, `seu_detected`)
- `EXIT` (`frames`, `timeouts`, `stale_episodes`, `budget_blown_windows`, `events_dropped`)

## Fault message

Defined in `include/tether_fault.h` (24 bytes, sent with `MsgSend` to `name_open("tether_flightctl", 0)`):

```c
struct tether_fault_msg {
    uint16_t type;      /* TETHER_FAULT_MSG_TYPE = 0x0300 */
    uint16_t version;   /* TETHER_FAULT_MSG_VERSION = 1 */
    uint32_t fault;     /* 1=CRASH, 2=HANG, 3=OVERRUN, 4=SEU, 5=CREEP (an overrun that ramps up) */
    uint32_t arg;       /* OVERRUN: dur ms (1..10000); CREEP: ramp ms (100..10000); SEU: bit index; CRASH/HANG: 0 */
    uint32_t arg2;      /* OVERRUN and CREEP (peak): extra CPU us/pass (1..10000); others: 0 */
    uint64_t fault_id;  /* non-zero; carried into events caused by this fault */
};
```

Validation errors return `EINVAL`; a second request while one is pending returns `EBUSY`; unknown messages return `ENOSYS`. Valid requests receive `EOK` before `FAULT_RX` is emitted and the request is handed to the control thread.

## Build and test

Build the QNX 8.0 binary (on the Linux/WSL2 host with QNX SDP 8.0 installed):

```bash
source ~/qnx800/qnxsdp-env.sh
make -C apps/flightctl
```

Run the host unit tests (no QNX or QEMU required; compiles `flightctl_core.c` with `-Wconversion` and checks `FC_PLANT_*` against `QuadPlant().params()`):

```bash
scripts/test-host.sh
```

Or run the C core test alone:

```bash
make -C apps/flightctl/test check
```
