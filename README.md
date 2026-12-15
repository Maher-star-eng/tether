# TETHER

**A real-time robot that survives its own crash.** Two new QNX 8.0 PCI drivers tie a QNX flight controller to a MuJoCo simulation, with a hardware watchdog that catches it when the software falls.

QNX Global Hackathon 2026: **Low-level Software** (also aiming at **Best use of QNX-specific Technologies**).

Interactive companion: [**Watchdog Lab**](docs/lab/index.html) (live at https://maher-star-eng.github.io/tether/lab/ once GitHub Pages is enabled).

### What happens in the demo

1. **Fly:** `flightctl` on QNX 8.0 flies a 1.0 kg MuJoCo quadrotor in a 500 Hz closed loop over shared memory (`devp-ivshmem` → `/dev/tether0`).
2. **Crash (tier 1):** a `SIGSEGV` in the controller; the QNX High Availability Manager (HAM) restarts it in about 12 ms, with no reboot.
3. **Hang (tier 2):** the controller hangs; it is caught (kicker or host ESC, whichever fires first), killed, restarted by HAM, and gets control back in the air.
4. **Whole-guest stall (tier 3):** both vCPUs are starved inside QNX (`seu-inject stall`, `STALL-01`), so `kicker` stops kicking `wdt-i6300esb` (`/dev/wdt0`). QEMU's `i6300esb` bites after about 1 s and emits a QMP `WATCHDOG` event.
5. **Safe descent and reset:** the host ESC model lands the drone at 0.4 m/s while QEMU resets the VM.
6. **Reboot and resume:** QNX reboots, the driver reads `0x1200` from the reload register (**last reset: WATCHDOG**), the ESC re-arms on the ground after 200 fresh valid commands, and the drone climbs back to `(0, 0, 1)` m.

![TETHER hardware watchdog recovery: 1.00 s countdown, 991.9 ms bite, upright safe descent, reboot 0x1200 LAST RESET: WATCHDOG, and climb back to 1.0 m](codelab/qnx-watchdog-never-fires/06-right-way-recovery.gif)

*Replayed from a recorded QNX 8.0 run on QEMU/KVM nested in WSL2 (`codelab/demo/codelab-demo-result.json`).*

**Zero-Hardware Shift-Left HIL:** TETHER validates closed-loop QNX 8.0 PCI drivers, `SCHED_SPORADIC` timing, HAM restarts, and hardware-watchdog recovery inside stock QEMU/KVM + MuJoCo before any physical target silicon or HIL bench exists. Across over 1,200 automated fault injections (`CAMP-01` + `SOFIE-03`/`04` + `BLACKBOX-01` + `LINKGUARD-01`), every safety claim is reproduced deterministically from the command line.

---

## For judges

Run `./tether judge` on Linux or WSL2 with `gcc` and Python ≥ 3.10 (**no QNX SDP or QEMU needed**). It runs every host test and prints the committed QEMU evidence.

| Claim | Evidence file | How to check |
|---|---|---|
| End-to-end scripted demo gate: 7/7 steps in 3 runs in a row (fly → crash → hang → stall → bite → safe descent → reboot `WATCHDOG` → resume) | `results/demo-qemu-1.json`, `-2.json`, `-3.json`, `docs/gates/2026-12-08.md` | `./tether judge` (reads the JSON) or `./tether demo` (live QNX + QEMU) |
| `kicker` + HAM recovery, restart-storm escalation, kicker-death backstop: 9/9 steps | `results/kh-qemu.json`, `results/kh-qemu-g286.json` (`KH-01`) | `python3 apps/kicker/test/run_kh_qemu.py` |
| 500 Hz `SCHED_SPORADIC` flight controller, replenishment proof, SEU fail-stop: 11/11 steps | `results/fc-qemu-rerun.json`, `results/fc-sched-proof.json` (`FC-02a`, `SCHED-06`) | `python3 apps/flightctl/test/run_fc_qemu.py` |
| `wdt-i6300esb` (`/dev/wdt0`) 11-step QEMU suite: 20 of 20 unattended runs | `results/wdt-qemu-x20.json`, `results/wdt-qemu.json` (`WDT-01`, `EVID-01`) | `python3 tools/wdtctl/run_wdt_qemu.py` |
| `devp-ivshmem` (`/dev/tether0`) 11-step QEMU suite: 20 of 20 unattended runs | `results/devp-qemu-x20.json`, `results/devp-qemu.json` (`DEVP-01`, `EVID-01`) | `python3 tools/tetherctl/run_devp_qemu.py` |
| Least privilege: `flightctl` gets `EPERM` on `ThreadCtl(_NTO_TCTL_IO)` and `EACCES` on `/dev/wdt0` | `results/fc-qemu-rerun.json` (steps 2–3), `results/kh-qemu.json` (steps 1, 7) | `./tether judge` |
| Host C and Python tests (1,759 C checks, 221 Python tests, plus 12 numpy predictor tests; 146 of 146 deliberate breakages caught when last counted) | `scripts/test-host.sh`, `tools/sofie/predictor/`, `docs/decisions.md` | `./tether judge` |
| Safety analysis and MuJoCo FTTI budget (`FDTI + FRTI < FTTI`) | `docs/safety.md`, `results/ftti-sim-wind0.json`, `results/ftti-sim-wind1n.json` | `python3 tools/ftti/ftti.py` |
| 1,000-fault campaign, 4 classes × 250: **1,000 of 1,000 passed**, 0 tier-1/2 faults escalated to a bite (`CAMP-01`) | `results/campaign-1000.json` | `python3 tools/campaign/run_campaign_qemu.py` |
| 30-minute fault-free hover: 0 false recoveries, 0 restarts, 0 watchdog events, 0 ESC mode changes (`FLIGHT-01`) | `results/flight30-qemu.json` | `python3 tools/flight30/run_flight30_qemu.py` |
| Cyclictest-style guest wake-up latency, 6 conditions × 60,000 samples (`LAT-01`) | `results/tether-latency.json` | `python3 tools/latency/run_latency_qemu.py` |
| Opt-in Ring-0 BAR2 flight recorder & cross-reset `.kev` resurrector (`devp-ivshmem -T`): **6 of 6 scenarios**, `traceprinter -f` exit 0 (0 errors), `PAUSE-01` closed (`BLACKBOX-01`) | `results/blackbox-qemu.json` | `python3 tools/blackbox/run_blackbox_qemu.py` |
| Opt-in `LinkGuard` PCI driver self-healing (`-H`/`-L`) & `SubTick` 500 µs polling (`-S`): **5 of 5 scenarios**, `4 ms` guest `DATA_RESUMED`, `0` ESC `SAFE` under `2.0 N` crosswind (`LINKGUARD-01`) | `results/linkguard-qemu.json` | `python3 tools/linkguard/run_linkguard_qemu.py` |
| Optional AI warning, **advisory only, never actuates**: SOFIE models in `flightctl-ai` evaluated against simple CPU and CPU-slope baselines (`SOFIE-03`, `SOFIE-04`) | `results/sofie-predictor.json`, `results/sofie-predictor-04.json` | `tools/sofie/predictor/README.md` |

---

## QNX technologies used

| API / feature | File | Test | Trace / event |
|---|---|---|---|
| PCI server API (`pci_device_find`, `pci_device_attach`, `pci_device_read_ba`, `pci_device_cfg_rd*`) + `mmap_device_memory` (BAR0/BAR2 and ECAM) | `drivers/common/pcimap.c`, `drivers/wdt-i6300esb/`, `drivers/devp-ivshmem/`, `tools/probe/` | `results/env-qnx-boot.json`, `results/wdt-qemu-x20.json`, `results/devp-qemu-x20.json` | `start` (`pci`, `bar0_phys`, `bar2_phys`, `ecam_ok`) |
| Resource managers (`resmgr_attach`, `iofunc_*`, `devctl`, unblock/close waiter cleanup) for `/dev/wdt0` (`0600`) and `/dev/tether0` (`0660`) | `drivers/wdt-i6300esb/`, `drivers/devp-ivshmem/`, `include/tether_bridge.h` | `test_wdt_core`, `test_bridge_core`, `run_wdt_qemu.py`, `run_devp_qemu.py` | `WDT_SET_TIMEOUT`, `WDT_KICK`, `WDT_GET_STATUS`, `WDT_GET_BOOT_CAUSE`; `TETHER_WAIT_FRAME`, `TETHER_PUT_CMD`, `TETHER_SET_FLAGS`, `TETHER_EVENT`, `TETHER_GET_STATS` |
| High Availability Manager (`ham_connect`, `ham_attach_self`, `ham_condition` `CONDDEATH` / `CONDHBEATMISSEDHIGH`, `ham_action_restart`, `ham_action_execute`, `HREARMAFTERRESTART`, `ham_heartbeat`) | `apps/flightctl/flightctl_qnx.c` (`FC-03`) | `results/kh-qemu.json` (steps 1, 3–5, 8), `results/demo-qemu-1..3.json` | `HAM_SETUP`, `CTL_DIED`, respawned `START` |
| `SCHED_SPORADIC` (`sched_ss_max_repl=32`, `sched_ss_init_budget`, `sched_ss_repl_period`) + per-thread CPU-time clock | `apps/flightctl/flightctl_qnx.c` (`FC-01`, `SCHED-06`) | `results/fc-sched-proof.json`, `results/fc-qemu-rerun.json` (steps 5, 7) | `START` (`sched:"sporadic"`), `FEATURES` (`passes_at_low_prio`, `cpu_permille`), `BUDGET_BLOWN` |
| Process manager abilities (`procmgr_ability` deny + lock for `IO`, `MEM_PHYS`, `INTERRUPT`, `SPAWN`, `SETUID`, `SETGID`, `PRIORITY`, `PATHSPACE`; a targeted non-root `PROCMGR_AID_CONNECTION`) | `apps/flightctl/flightctl_qnx.c`, `apps/kicker/kicker_qnx.c` | `results/fc-qemu-rerun.json` (steps 2–3), `results/kh-qemu.json` (steps 1, 7) | `LEAST_PRIV` (`ok:true`, `io_errno:1`, `wdt_errno:13`) |
| Native message passing and pulses (`name_attach`, `MsgSend`, `MsgSendPulse`, `ConnectClientInfo`, 1 ms `CLOCK_MONOTONIC` timer pulse) | `apps/flightctl/flightctl_qnx.c`, `apps/kicker/kicker_qnx.c`, `apps/seu-inject/seu_inject.c`, `drivers/devp-ivshmem/` | `test_flightctl_core`, `test_kicker_core`, `results/kh-qemu-g286.json` | `KICKER_CONNECTED`, `CTL_REGISTERED`, `FAULT_SENT`, `FAULT_RX` |
| vCPU pinning (`ThreadCtl` `_NTO_TCTL_RUNMASK` + max-priority `SCHED_FIFO` threads) | `apps/seu-inject/seu_inject.c` (`STALL-01`) | `results/demo-qemu-1..3.json` (step 4) | `STALL_BEGIN` → QMP `WATCHDOG` |
| System logging and kernel trace markers (`slog2`, `trace_logf`) | `drivers/wdt-i6300esb/`, `drivers/devp-ivshmem/`, `apps/flightctl/flightctl_qnx.c`, `apps/kicker/kicker_qnx.c` | `results/wdt-qemu.json` (step 11), `results/devp-qemu.json` (step 11) | `slog2info` records + `trace_logf()` events lined up with the JSONL log |
| Ring-0 persistent BAR2 kernel trace (`procnto-smp-instr`, `TraceEvent` `_NTO_TRACE_SETBUFFER` / `_NTO_TRACE_SETRINGMODE`, 0 reader threads) + `PROCMGR_EVENT_PROCESS_CREATE` live PID roster | `drivers/devp-ivshmem/`, `include/tether_ktrace.h`, `tools/tetherctl/`, `host/bridge/ktrace.py` | `test_ktrace_core`, `test_ktrace.py`, `results/blackbox-qemu.json` (scenarios 1–6) | `HOST_BLACKBOX_AUTOPSY`, `WATCHDOG_AUTOPSY`, `PAUSE_AUTOPSY`, `traceprinter -f` (`0` errors) |
| `ChannelCreatePulsePool` + `dispatch_create_channel` + `PROCMGR_EVENT_PATHSPACE` zero-backoff `/dev/tether0` reopen + `TIMER_TOLERANCE`/`TIMER_PRECISE` sub-tick polling | `drivers/devp-ivshmem/`, `drivers/common/pcimap.c`, `apps/flightctl/flightctl_qnx.c`, `apps/kicker/kicker_qnx.c` | `results/linkguard-qemu.json` (scenarios 1–5) | `DATA_RESUMED` (`stale_ms = 4` ms), `SAFE_REQ_SET` (`ok:true`), `2.01x` tick rate |
| Security policies (`secpol`) | **Not used** (out of scope by design); isolation uses POSIX UIDs/GIDs, `0600`/`0660` device modes and `procmgr_ability()` | — | — |

---

## Architecture

```mermaid
graph LR
  subgraph Host["Linux host (Ubuntu 24.04 on WSL2 + nested KVM)"]
    PLANT["MuJoCo quadrotor (1 kHz)"]
    ESC["ESC safe-state model\n(300 ms staleness + safe descent)"]
    BRIDGE["sim_bridge (500 Hz frames\n+ event-ring reader)"]
    QMP["QMP listener"]
    DASH["Read-only dashboard"]
    ORCH["Fault orchestrator"]
    PLANT <--> ESC
    ESC <--> BRIDGE
    QMP -->|"QMP WATCHDOG"| ESC
    BRIDGE --> DASH
  end

  subgraph QEMU["QEMU q35 device models"]
    SHM[("ivshmem-plain BAR2\n(4 MiB shared memory)")]
    HWDT["i6300esb watchdog\n(PCI 8086:25ab)"]
  end

  subgraph Guest["QNX 8.0 guest (x86_64, 2 vCPUs)"]
    DEVP["devp-ivshmem -> /dev/tether0\n(1 ms poll pulse, 0660)"]
    FCTL["flightctl (uid 1000)\nSCHED_SPORADIC, 500 Hz"]
    KICK["kicker (uid 1001)\n50 ms health-gated kicks"]
    WDTD["wdt-i6300esb -> /dev/wdt0\n(ECAM + BAR0 MMIO, 0600)"]
    HAMD["HAM (CONDDEATH +\n1 s heartbeat backstop)"]
    SEU["seu-inject\n(crash / hang / overrun / seu / stall)"]

    DEVP <-->|"WAIT_FRAME / PUT_CMD / EVENT"| FCTL
    FCTL -->|"health pulse"| KICK
    KICK -->|"SET_FLAGS (safe_state_req)"| DEVP
    KICK -->|"SIGKILL on hang/overrun"| FCTL
    KICK -->|"WDT_KICK / BOOT_CAUSE"| WDTD
    HAMD -->|"restart / backstop slay"| FCTL
    SEU -->|"MsgSend / vCPU stall"| FCTL
  end

  BRIDGE <-->|"seqlock state/cmd + sync + evring"| SHM
  SHM <--> DEVP
  WDTD -->|"MMIO unlock + kick"| HWDT
  HWDT -->|"stage-2 expiry"| QMP
  HWDT -.->|"VM reset"| Guest
  ORCH -.->|"serial / QMP"| SEU
```

### Drivers

- **`wdt-i6300esb` → `/dev/wdt0` (PCI `8086:25ab`, mode `0600`):** maps the 16-byte BAR0 MMIO and the device's 4 KB ECAM page (`drivers/common/pcimap.c`), caches and clears the `0x1200` previous-reboot flag once at start-up, never sets the `LOCK` (nowayout) bit, and never disarms on exit (`WDT-01`).
- **`devp-ivshmem` → `/dev/tether0` (PCI `1af4:1110`, mode `0660`):** maps the 256-byte BAR0 (reads `IVPOSITION`) and the 4 MiB BAR2, polls `hdr.host_seq` on a 1 ms `CLOCK_MONOTONIC` timer pulse (`GATE-01`), and exposes copy-through `devctl`s so unprivileged clients never map physical memory (`DEVP-01`). With opt-in `-T` (`BLACKBOX-01`), it arms `procnto-smp-instr` in zero-thread Ring-0 ring mode onto dual 1.0 MiB BAR2 banks above the untouched v1 ABI, discriminates same-boot restarts via `/dev/shmem/tether_ktrace_nonce`, and flips banks across a hardware reset. With opt-in `-H` (`LINKGUARD-01`), it self-attaches to HAM `CONDDEATH` (detaching cleanly on `SIGTERM`), while `flightctl -L` (`PROCMGR_EVENT_PATHSPACE`) and `kicker -L` reopen `/dev/tether0` with zero backoff (`4 ms` guest `DATA_RESUMED`). With opt-in `-S`, it switches the single-thread timer pulse to 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE`.

### Three recovery tiers, plus an independent host ESC

- **Tier 1 (process crash / SEU fail-stop):** `flightctl` dies (`SIGSEGV`, or `SIGABRT` on a golden-copy SEU mismatch) → HAM's `CONDDEATH` restarts it in about 12 ms (`KH-01`); the host ESC holds the last valid command meanwhile.
- **Tier 2 (hang / CPU overrun):** `kicker` sees a heartbeat older than 300 ms, or CPU use over 50 % in 1 s. It sets `safe_state_req`, sends `SIGKILL` to `flightctl`, and keeps kicking for a bounded 286 ms grace window (`HANG-01`, `THRESH-02a`) while HAM restarts `flightctl`. Control is handed back in the air after 100 consecutive fresh valid commands (200 ms) with tilt under 20° (`ESC-04`).
- **Tier 3 (whole-guest stall / kicker death / more than 3 recoveries in 10 s / grace expiry):** kicks stop → `i6300esb` bites after about 1.0 s → QMP `WATCHDOG` locks the host ESC into a full landing (no hand-back in the air) while QEMU resets the VM → the guest reports `BOOT_CAUSE: WATCHDOG` and resumes after touchdown (`DEMO-01`, `KD-01`).
- **Independent host ESC layer (`ESC-04`):** whatever QNX is doing, 300 ms of command silence (sim time) puts the host ESC into `SAFE` (`esc_cmd_stale`). This keeps a frozen command from flipping a disturbed quadrotor during the 1 s watchdog window.

---

## Results

> **Timing label (`ENV-02`, `CLOCK-01`):** every guest/VM number below was measured on **QEMU/KVM nested in WSL2** (Ubuntu 24.04 on Windows 11 Hyper-V). Use them for comparison, not as bare-metal claims. Each number uses one named clock (`host`, `guest`, or `guest→host via sync`).

| Metric | Measured value | Clock | Source |
|---|---|---|---|
| Crash / kill → HAM respawn (`START`) | p50 10.2 ms, p99 11.8 ms (n = 7); repeat p50 8.0 ms, p99 12.5 ms | guest | `results/kh-qemu.json`, `results/kh-qemu-g286.json` |
| Crash / kill → `kicker` `RECOVERED` (includes the 100 ms hold) | p50 150.1 ms, p99 156.9 ms (n = 7); repeat p50 150.0 ms, p99 150.1 ms | guest | `results/kh-qemu.json`, `results/kh-qemu-g286.json` |
| `kicker` post-kill grace window | 286 ms (156.9 ms p99 + 129 ms worst VM pause, rounded up) | guest | `docs/decisions.md` `THRESH-02`, `THRESH-02a` |
| Crash injection → host detection (gate runs 1–3) | 31.0 ms, 24.0 ms, 28.0 ms | host | `results/demo-qemu-1..3.json` (step 2) |
| Tier-2 faults that escalated to a watchdog bite | 0 of 5 (first run), 0 of 5 (286 ms grace repeat) | count | `results/kh-qemu.json`, `results/kh-qemu-g286.json` |
| Watchdog enable → QMP `WATCHDOG` (1.0 s timeout, 20 runs) | 995.6–1009.5 ms (single-run baseline 993.9 ms) | host | `results/wdt-qemu-x20.json`, `results/wdt-qemu.json` |
| Driver killed (`slay`) → QMP `WATCHDOG` (20 runs) | 993.7–1004.1 ms (single-run baseline 1002.0 ms) | host | `results/wdt-qemu-x20.json`, `results/wdt-qemu.json` |
| `KICKS_WITHHELD` (more than 3 restarts) → QMP `WATCHDOG` | 978.1 ms | guest→host via sync | `results/kh-qemu.json` (step 6) |
| Kicker killed (`KD-01`) → QMP `WATCHDOG` / ESC reaction | 1010.1 ms to `WATCHDOG`; 0.05 ms QMP → ESC `SAFE` | host | `results/kh-qemu.json` (step 9) |
| Whole-guest stall (`STALL-01`) → QMP `WATCHDOG` | inside the 0.8–1.5 s window in 3 of 3 gate runs | host | `results/demo-qemu-1..3.json`, `docs/gates/2026-12-08.md` |
| `devp-ivshmem` 500 Hz bridge (FIFO 50, 60 s) | 499.8 answers/s, 0.047 % missed, echo p99 2.31 ms (2.17–2.39 ms over 20 runs) | host | `results/devp-qemu.json`, `results/devp-qemu-x20.json` |
| `SCHED_SPORADIC` low-priority passes (`-M 4` vs `-M 32`) | 10.9 % → 0.0 %; thread CPU p99 9 ‰ | guest | `results/fc-sched-proof.json` (`SCHED-06`) |
| `flightctl` 45 s hover, lost frames (`FC-02a`, limit ≤ 1 %) | 0.07 % (16 / 22,387) unanswered; 0.03 % (12 / 44,782) ≥ 3 ms old | host | `results/fc-qemu-rerun.json` (step 4) |
| ESC `missed_frames` (≥ 2 ms old, 1-step jitter, **reported with no limit**) | 2.90 % (1,298 / 44,782) in hover; 3,235 / 83,332, 1,723 / 83,469, 1,851 / 83,071 in gate runs 1–3 | host | `results/fc-qemu-rerun.json`, `results/demo-qemu-1..3.json` (`FC-02a`) |
| VM stalls over 100 ms (`EVID-02`) | 0 in all counted gate, `FC-02` and `KH-01` runs (up to 129.1 ms during Windows standby in the overnight x20 batch) | host / guest | `results/demo-qemu-1..3.json`, `results/devp-qemu-x20.json` |
| Campaign (`CAMP-01`, seed 42): fault → detection, p50 / p99 / max | crash 32.7 / 41.0 / 43.7 ms; hang 334 / 367 / 394 ms; overrun 1,210 / 1,701 / 1,726 ms (1 s CPU window); stall → `WATCHDOG` 986 / 1,035 / 1,071 ms | host | `results/campaign-1000.json` |
| Campaign: detection → recovered, p50 / p99 / max | crash 137 / 162 / 165 ms; hang 150 / 163 / 166 ms; overrun 150 / 164 / 165 ms; stall (bite → landing → reboot → back in hover) 25.5 / 27.0 / 27.4 s | host | `results/campaign-1000.json` |
| Campaign failures | 0 of 250 per class; 95 % upper bound 1.2 % per class (rule of three); no VM stall over 100 ms | count | `results/campaign-1000.json` |
| 30-minute fault-free hover (`FLIGHT-01`) | 0 false recoveries, restarts, watchdog events or ESC mode changes; max drift 0.031 m; no VM stall over 100 ms | host | `results/flight30-qemu.json` |
| `tether-latency`, 1 kHz wake-up lateness, p50 / p99 / max (`LAT-01`; QNX clock tick is 1 ms, so up to ~1 ms late is expected) | idle 374 µs / 1.07 ms / 15.0 ms; host stress 491 µs / 1.00 ms / 23.7 ms; guest stress 498 µs / 0.82 ms / 3.6 ms; guest stress pinned to CPU 1: 238 µs / 0.53 ms / 1.15 ms | guest | `results/tether-latency.json` |
| `BlackBox` (`devp-ivshmem -T`) QMP `.kev` autopsy decode during safe descent (`STALL-01`, `KD-01`, `RESTART_STORM`) | 2.21 ms, 2.13 ms, 2.13 ms decode (2.64–2.90 ms total); 62,616–63,255 Ring-0 events/bank; `traceprinter -f` exit 0 (0 errors) | host | `results/blackbox-qemu.json` (scenarios 1–3) |
| `BlackBox` `PAUSE-01` in-place Ring-0 scan & 500 Hz A/B (`-T` off vs `-T` on, 0 reader threads) | scan 13.7–48.6 µs (< 60 µs budget); 499.83 answers/s both modes, echo p50 2.01 ms (0.00 ms delta), p99 3.05 ms off vs 2.99 ms on | guest | `results/blackbox-qemu.json` (scenarios 5–6) |
| `LinkGuard` (`-H`/`-L`) PCI driver crash (`SIGSEGV` calm hover, `SIGKILL` under `2.0 N` crosswind) & post-crash Tier-2 `kicker -L` | `DATA_RESUMED` `stale_ms = 4` ms (vs `1,099 ms` baseline); host ESC stayed `GUEST` (`safe_entries = 0`, `max_stale_ms = 25.0 ms`); `0.0 m` sag (`z_min = 1.021 m`), `max_tilt_deg = 14.7°`; `kicker -L` `SAFE_REQ_SET` `ok:true` (`149 ms` `RECOVERED`, `1` in-air handback, `0` bites); `0` respawns on `SIGTERM` | guest / host | `results/linkguard-qemu.json` (scenarios 1–4) |
| `SubTick` (`devp-ivshmem -H` vs `-H -S` 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE`) | 499.67 vs 499.75 answers/s (`2.01x` ticks: `38,886` vs `19,347`); missed frames `0.050 % -> 0.033 %`; echo p50 `2.01 ms` both; **echo p99 `3.17 ms -> 2.61 ms` (`-560 µs`)**; **max tick lateness `2.02 ms -> 1.17 ms` (`-42%`)** | guest | `results/linkguard-qemu.json` (scenario 5) |

---

## AI warning (advisory only, never actuates)

`flightctl-ai` is an optional build of `flightctl` that runs a small MLP, exported with ROOT's SOFIE (`kNoWeightFile`, no `SOFIE_common.hxx`), on each 10 ms feature window. Its output goes into the event log and a dashboard chip. It never changes control, heartbeats or kicks; the hardware watchdog alone decides.

- **Step faults (`SOFIE-03`, 12→16→1, `results/sofie-predictor.json`):** **matches a simple CPU threshold; does not beat it.** Held-out window AUC is **0.995** for both (`results/campaign-100.json`, 100 faults; trained on 400 faults in `results/campaign-400.json`). Both warned on 25 of 25 step overruns a median **1.15 s** before the kicker's `OVERRUN`, and on **0 of 25** sudden hangs and **0 of 25** sudden stalls (no lead over a sudden watchdog bite). Guest inference CPU time: **205–223 ns** (QEMU/KVM nested in WSL2).
- **Gradual + step faults (`SOFIE-04`, 24→16→1 adding 5-window slopes, `results/sofie-predictor-04.json`):** tested by adding 2–6 s linear-ramp `creep-overrun` and `creep-stall` classes (`seu-inject`; training `seed 13` 398/400 passed in `results/campaign-mix-400-13.json`; held-out `seed 17` **200/200 passed** in `results/campaign-mix-200-17.json`).
  - **Under the fixed `SOFIE-04` rule (`mlp_better_than_both_baselines: false`), it matches/trades off between the two simple baselines rather than beating both at once.**
  - Held-out window AUC: **0.876** (MLP) vs **0.719** (`cpu_permille ≥ 226`) vs **0.653** (5-window CPU slope `≥ 5.5`).
  - On gradual faults, the 24-input MLP warned on **50 of 50 `creep-overrun`** faults (median **3.49 s** before kicker `OVERRUN`, vs **2.44 s** for the CPU threshold) and **50 of 50 `creep-stall`** faults a median **2.94 s** before QMP `WATCHDOG` (**2.17 s** before the kicker on the 14/50 the kicker caught first), whereas the CPU threshold caught **0 of 50 `creep-stall`** faults (controller CPU stays low while external vCPU load rises).
  - Trade-off and limits: the MLP emitted **654 false warnings/h** in normal flight (182 in 0.278 h, precision 0.630) vs **0/h** for the CPU threshold (precision 1.000) and **25,090/h** for the noisy CPU-slope trigger (precision 0.396, pooled creep lead 4.03 s vs 3.23 s). Sudden hangs (1/25) and sudden stalls (0/25) still give almost no warning.
  - Guest inference CPU time (`flightctl-ai`, 24 inputs): **412–426 ns** across 4 starts (QEMU/KVM nested in WSL2). Rules and per-class tables: `docs/decisions.md` `SOFIE-03`, `SOFIE-04`.

---

## What we learned

- **HAM's 1 s minimum heartbeat (`QNX-DOC-06`, `HANG-01`):** `HAMHBEATMIN` in SDP 8.0 `ha/ham.h` is 1 s. That is slower than a pushed quadrotor flips (`THRESH-01`) and too close to our 1 s watchdog. So `kicker` catches hangs at 300 ms and kills `flightctl`, and HAM's fast `CONDDEATH` path (11.8 ms p99) restarts it. HAM's heartbeat stays as a backstop.
- **Sporadic replenishment limit (`SCHED-06`):** every blocking `devctl` (`MsgSend`) in `flightctl` schedules one sporadic replenishment. Two or more blocks per 2 ms cycle used up `sched_ss_max_repl` = 4 and dropped the thread to low priority on 10.9 % of passes, at 0.9 % CPU. Raising it to 32 cut that to 0.0 %.
- **Exact-width config writes on `i6300esb` (`ENV-06`, `CODELAB-01`):** QEMU's `i6300esb` model only acts on exact-width config writes (16-bit at `0x60` CONFIG, 8-bit at `0x68` LOCK). In our setup the `pci_device_cfg_wr8/16` path delivered them as 4-byte writes (`results/env06-cfg-width.json`), so the watchdog never started. `wdt-i6300esb` maps the device's 4 KB ECAM page and does exact `uint16_t` and `uint8_t` stores.
- **Virtual-clock watchdog and in-guest stalls (`STALL-01`):** QEMU's `i6300esb` runs on `QEMU_CLOCK_VIRTUAL`, so QMP `stop` pauses the watchdog together with the VM, and a host `SIGSTOP` delays the timer until resume. Whole-system stalls must be made inside QNX: `seu-inject stall` pins a max-priority `SCHED_FIFO` busy loop to every vCPU.
- **Cross-UID pulses need `PROCMGR_AID_CONNECTION` (`KH-01` rehearsals):** after `flightctl` (uid 1000) and `kicker` (uid 1001) dropped root, `MsgSendPulse` failed with `EPERM`. `flightctl` now keeps `PROCMGR_AID_CONNECTION` (locked) in its non-root domain, while still denying `IO`, `MEM_PHYS`, `INTERRUPT` and `SPAWN`.
- **Shared-memory flags outlive VM resets (`KH-01` rehearsals):** `ivshmem-plain` BAR2 is backed by a host file, so a `safe_state_req = 1` set before a bite survived the reset and blocked re-arming on the next boot. `kicker` (the flag's only writer) now clears it at start-up (`SAFE_REQ_INIT`); the host ESC still enforces touchdown after `qmp_watchdog` (`ESC-04`).
- **5–22 ms guest pauses (`PAUSE-01`, empirically closed by `BLACKBOX-01`):** host per-step traces show a few 5–22 ms guest pauses per 45 s run, explaining almost all (0.07–0.17 %) unanswered 500 Hz frames while staying far below the 300 ms kicker and ESC limits. Scanning the active BAR2 Ring-0 head buffers in 13.7–48.6 µs (`devp-ivshmem -T`, `results/blackbox-qemu.json` scenario 5) proved that multi-ms `RDTSC` jumps under host CPU contention (13.6–16.1 ms) contain **0** guest Ring-0 kernel or IRQ events (`HYPERVISOR_VCPU_STEAL`), separating hypervisor vCPU steal from guest preemption.

---

## Build and run

### Prerequisites (`VERSIONS.md`)

- **Host only (judge mode):** Linux or WSL2 with `gcc` and Python ≥ 3.10. For the MuJoCo tests, create `.venv` and install `host/requirements.txt`.
- **Full QEMU + QNX mode:** Ubuntu 24.04 (tested under WSL2 with nested KVM, `/dev/kvm` accessible), `qemu-system-x86_64` 8.2.2, and **QNX SDP 8.0** (8.0.6 plus the High Availability Manager package) under the free QNX Everywhere non-commercial licence.
  *No QNX SDP files or licence are in this repository.*

### Commands

```bash
# 1. Judge mode (clean checkout, no QNX SDP or QEMU needed):
./tether judge

# 2. Build the QNX drivers/apps and the headless x86_64 QEMU image (needs QNX SDP 8.0):
source ~/qnx800/qnxsdp-env.sh
./tether build

# 3. Boot the QNX 8.0 guest with i6300esb, ivshmem-plain and QMP:
./tether run

# 4. Run the 7-step scripted fault-recovery demo once (or: ./tether judge --qemu):
./tether demo

# 5. Inside QNX (when devp-ivshmem runs with opt-in -T), inspect a post-reset autopsy or export a .kev trace:
tetherctl autopsy
tetherctl dump-kev /tmp/watchdog-bite.kev

# 6. Run LinkGuard + SubTick (-H/-L/-S) 5-scenario QEMU suite (needs QNX SDP 8.0 + QEMU):
.venv/bin/python tools/linkguard/run_linkguard_qemu.py
```

---

## Limits and honesty

- **VM timings only:** every latency is from QEMU/KVM nested in WSL2, not QNX on real hardware (`ENV-02`).
- **Not certified:** TETHER is a prototype and makes **no** ISO 26262, ASIL or DO-178C claim (`docs/safety.md`).
- **Watchdog driver privilege (`CODELAB-04`):** `wdt-i6300esb` keeps its I/O privilege and writes ECAM `0x60`/`0x68` when it handles `WDT_SET_TIMEOUT`, `WDT_ENABLE` or `WDT_DISABLE`. Access control is `/dev/wdt0` (mode `0600`, owned by `kicker`'s user), not one-shot arming at boot.
- **Run counts:** the driver suites ran 20 times and the demo gate 3 times in a row; `fc-qemu-rerun`, `kh-qemu`, `kh-qemu-g286`, `blackbox-qemu` (`BLACKBOX-01`), and `linkguard-qemu` (`LINKGUARD-01`) are single counted runs. The 1,000-fault campaign (`CAMP-01`) ran once (seed 42); `FLIGHT-01`, `LAT-01`, and the `SOFIE-03`/`SOFIE-04` feature campaigns (`campaign-400`, `campaign-100`, `campaign-mix-400-13`, `campaign-mix-200-17`) are single seeded runs.
- **Stage-1 interrupt (`QEMU-WDT-09`):** QEMU's `i6300esb` does not deliver a stage-1 interrupt, so tier 3 relies on stage-1 + stage-2 expiry and the QMP `WATCHDOG` event.

---

## Codelab and licence

- **Codelab:** [`codelab/`](codelab/): *"Why your QNX watchdog never fires"*, a QNX 8.0 PCI watchdog tutorial built around the `ENV-06` exact-width config-write finding (`qnx/codelabs` format).
- **Licence:** Apache-2.0. See [LICENSE](LICENSE).
