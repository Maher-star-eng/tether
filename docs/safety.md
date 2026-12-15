# TETHER safety one-pager (FMEA-lite and FTTI budget)

> **Not certified.** TETHER is an open-source hackathon prototype. It is **not certified** to any safety standard and makes **no ISO 26262, ASIL, DO-178C or airworthiness claim**. Plant limits below are labelled **MuJoCo sim on host (physics only, no QEMU/QNX timing)** (`tools/ftti/README.md`). Detection and recovery timings are labelled **QEMU/KVM nested in WSL2** (`ENV-02`), follow the one-clock rule (`CLOCK-01`), and are for comparison only.

## 1. Scope

TETHER controls a simulated 1.000 kg X-quadrotor (`host/sim/quad.xml`, hover at 1.0 m) from a QNX 8.0 guest over shared memory at 500 Hz. It guards against process, guest-OS and bridge faults with three QNX recovery tiers plus an independent host-side ESC safe-descent model (`ESC-01`, `ESC-04`).

---

## 2. FMEA-lite (10 failure modes)

| # | Failure mode | Detection | Reaction | Tier | Evidence |
|---|---|---|---|---|---|
| 1 | **`flightctl` crash** (`SIGSEGV`) | HAM `CONDDEATH`; `kicker` logs `CTL_DIED` | HAM `ham_action_restart` respawns `flightctl` (11.8 ms p99 to `START`, guest clock); host ESC holds the last valid command during the gap | 1 | `results/kh-qemu.json` (step 3), `results/demo-qemu-1..3.json` (step 2) |
| 2 | **`flightctl` hang** (control thread stuck, process alive) | `kicker` heartbeat age ≥ 300 ms (`HANG`); independent host ESC staleness ≥ 300 ms (`esc_cmd_stale`); HAM 1 s heartbeat backstop (`CONDHBEATMISSEDHIGH`) | `kicker` sets `safe_state_req`, sends `SIGKILL`, keeps kicking for the 286 ms grace window; ESC starts a 0.4 m/s safe descent; HAM restarts `flightctl`; hand-back in the air after 100 fresh commands (200 ms) with tilt under 20° | 2 | `results/kh-qemu-g286.json` (steps 4, 8), `results/demo-qemu-1..3.json` (step 3) |
| 3 | **`flightctl` CPU overrun** | Per-thread CPU clock over 500 ms in a 1,000 ms window (50 %, `THRESH-02`); `budget_blown` in the health pulse and `ham_heartbeat()` withheld | `kicker` logs `OVERRUN`, sets `safe_state_req`, kills `flightctl` within the 286 ms grace window; HAM restarts a clean process | 2 | `results/fc-qemu-rerun.json` (step 7), `results/kh-qemu-g286.json` (step 5) |
| 4 | **SEU bit-flip in controller state** | Pre-step check compares plant parameters and reference against start-up golden copies and bounds-checks the PID integrator (`FC-01`) | Fail-stop: `flightctl` logs `SEU_DETECTED` and calls `abort()`; HAM restarts a clean process (low integrator bits inside the clamp stay benign) | 1 | `results/fc-qemu-rerun.json` (step 8), `test_flightctl_core` |
| 5 | **Whole-guest stall** (all vCPUs starved, `STALL-01`) | Host ESC sees 300 ms of command silence; `kicker` starves and `i6300esb` stage 1 + 2 (1.0 s) expires on `QEMU_CLOCK_VIRTUAL` → QMP `WATCHDOG` | ESC enters `SAFE` at 300 ms (`esc_cmd_stale`), upgrades to `qmp_watchdog` on the bite (no hand-back in the air), lands at 0.4 m/s while the VM resets; reboot logs `BOOT_CAUSE: WATCHDOG` (`0x1200`) and re-arms on the ground | 3 | `results/demo-qemu-1..3.json` (steps 4–7), `docs/gates/2026-12-08.md` |
| 6 | **`kicker` death** (`KD-01`) | The driver leaves the watchdog armed on close/exit (`WDT-01`); missing kicks → bite after 1010.1 ms (host clock) → QMP `WATCHDOG` | `flightctl` keeps flying until the bite; QMP `WATCHDOG` puts the ESC in `SAFE` (`qmp_watchdog`, 0.05 ms) → full landing + VM reset | 3 | `results/kh-qemu.json` (step 9), `results/wdt-qemu-x20.json` (step 10) |
| 7 | **Restart storm** (repeated crashes) | `kicker` counts more than 3 recoveries in 10 s (`too_many_recoveries`) | `kicker` raises `safe_state_req` and withholds kicks (`KICKS_WITHHELD`); `i6300esb` bites 978.1 ms later → safe landing + VM reset | 3 | `results/kh-qemu.json` (step 6), `results/kh-qemu-g286.json` (step 6) |
| 8 | **`devp-ivshmem` driver crash/restart** | `flightctl` gets `DEVP_ERROR` or a 20 ms `TETHER_WAIT_FRAME` timeout (`DATA_STALE`) while still beating to `kicker` | Default: `flightctl` reconnects without restarting (`DATA_RESUMED` 1,099 ms, `fc-qemu-rerun.json`); ESC enters `esc_cmd_stale` if outage reaches 300 ms. With opt-in `LinkGuard` (`-H`/`-L`): HAM `CONDDEATH` respawns `devp-ivshmem` and `PROCMGR_EVENT_PATHSPACE` reconnects `flightctl` with **`4 ms` guest `DATA_RESUMED`** (`0` `esc_cmd_stale` trips even under a `2.0 N` push), and `kicker -L` reopens `/dev/tether0` (`SAFE_REQ_SET` `ok:true`) | Host ESC / driver | `results/fc-qemu-rerun.json` (step 11), `results/devp-qemu-x20.json`, `results/linkguard-qemu.json` (scenarios 1–4) |
| 9 | **Stale `safe_state_req` after a VM reset** | Host-backed BAR2 survives the guest reset; `kicker` found the flag still set on boot (`KH-01` rehearsals) | `kicker` clears `safe_state_req` at start-up (`SAFE_REQ_INIT`); the ESC independently blocks re-arming until `LANDED` after `qmp_watchdog` (`ESC-04`) | 3 / boot | `results/kh-qemu.json` (steps 7, 9), `results/demo-qemu-1..3.json` (step 6) |
| 10 | **Corrupt or stale commands at the host bridge** | Host ESC checks seqlock freshness, finite motor values in [0, 1] (`BRIDGE-03`) and 300 ms sim-time staleness (`ESC-04`) | Out-of-range or `NaN` commands rejected (`unsafe_cmds = 0`); 300 ms of command silence triggers safe descent independently of QNX | Host ESC | `results/fc-qemu-rerun.json` (step 4), `ESC-04` (12 of 12 deliberate breakages caught) |

---

## 3. FTTI budget (`FDTI + FRTI < FTTI`)

### Plant limits (MuJoCo sim on host, 1.0 m hover, 10 ms sweep step)

From `tools/ftti/README.md`, `results/ftti-sim-wind0.json`, `results/ftti-sim-wind1n.json`, and `docs/decisions.md` (`FTTI-01`, `THRESH-01`):

- **`hold_last`** (ESC holds the last valid hover command, 0 N and 1 N constant wind): **FTTI ≥ 2,000 ms** (the sweep ceiling; under 1 N wind the drift reaches 0.5 m at 1,000 ms and 1.0 m at 1,410 ms, with no floor impact).
- **`hold_last` under a 2 N lateral push** (`THRESH-01`): frozen hover commands tilt 12° at 200 ms, 53° at 500 ms, 97° at 700 ms, and flip the quadrotor by 1,000 ms. A takeover under an active push must start well before 500 ms. (A swept FTTI for the 2 N push: **not measured**; 500 ms / 53° is used below as the conservative limit.)
- **`cut_all`** (all 4 motors zeroed): **FTTI = 310 ms** (320 ms exceeds the 1.0 m/s landing limit).
- **`motor0_dead`** (one motor commanded to zero): **FTTI = 140 ms**.

### Detection + reaction (QEMU/KVM nested in WSL2)

The host ESC holds the last valid command while the guest is silent (`ESC-01`), so crashes, hangs and stalls run in `hold_last` mode until `flightctl` resumes or safe descent takes over.

| Fault | FDTI (fault → detection) | FRTI (detection → actuation) | FDTI + FRTI | Limit | Margin |
|---|---|---|---|---|---|
| **Tier 1: crash** (command held until HAM respawn) | 24.0–31.0 ms (host, `demo-qemu-1..3.json` step 2) | 11.8 ms p99 kill → `START` (guest, `kh-qemu.json`) | about 43 ms (sums two clocks; order of magnitude only) | 500 ms (2 N push, 53°); 2,000 ms (`hold_last`, 1 N wind) | more than 450 ms vs push |
| **Tier 2: hang, host ESC path** (won the hangs in `KH-01` and `DEMO-01`, `KH-01a`) | 300.0 ms (sim time, `ESC-04`) | ≤ 1.0 ms (next 1 kHz physics step enters safe descent) | 301 ms | 500 ms (2 N push) | about 199 ms |
| **Tier 2: hang, `kicker` path** | 302–348 ms (guest, `kh-qemu.json` step 4: 300 ms limit + 50 ms tick) | about 1 ms (host 1 kHz step reads the BAR2 flag) | 303–349 ms | 500 ms (2 N push) | 151–197 ms |
| **Tier 3: whole-guest stall** (`STALL-01`) | Plant takeover: 300.0 ms (`ESC-04`). VM reset: 993.7–1009.5 ms (`wdt-qemu-x20.json`) | ≤ 1.0 ms (ESC → safe descent); 0.05 ms (QMP `WATCHDOG` → tier-3 lock, `kh-qemu.json`) | 301 ms to descent start; about 1 s to VM reset | 500 ms (2 N push); 2,000 ms (`hold_last`, 1 N wind) | about 199 ms; descent is already running about 700 ms before the bite |
| **Tier 3: `kicker` death** (`KD-01`; `flightctl` keeps flying until the bite) | 1010.1 ms (host, `kh-qemu.json` step 9) | 0.05 ms (QMP `WATCHDOG` → safe descent) | no control gap: the controller flies normally until the bite | — | — |

### What the budget shows

A 1.0 s hardware watchdog alone meets `FDTI + FRTI < FTTI` in steady 1 N wind (about 1,010 ms < 2,000 ms), but **would fail on its own** against a 2 N lateral push during a silent hang or stall (the drone flips by 1,000 ms, `THRESH-01`). Adding the 300 ms `kicker` check (`HANG-01`) and the independent 300 ms host ESC staleness timeout (`ESC-04`) brings the worst-case safe-descent start down to about 301 ms. The `i6300esb` stays as the last-resort hardware backstop that recovers a wedged OS (tier 3). Faults that send valid but wrong motor values (`motor0_dead`, FTTI 140 ms) and physical rotor failures are outside what staleness checks can catch.

---

## 4. Passive post-reset and live Ring-0 forensics (`devp-ivshmem -T`, `BLACKBOX-01`)

- **Strictly observational (zero actuation, untouched v1 ABI):** when launched with opt-in `-T`, `devp-ivshmem` points QNX 8.0's instrumented microkernel (`procnto-smp-instr`) directly at two `1.0 MiB` physical ring banks in `ivshmem-plain` BAR2 (`0x040000` and `0x140000`, above the untouched `0x000000..0x011008` v1 control region) via `_NTO_TRACE_SETBUFFER` + `_NTO_TRACE_SETRINGMODE` (**0 user-space reader threads**). Without `-T`, `devp-ivshmem` maps `TETHER_SHM_MIN` (`69,640` B) and runs zero tracing branches. `-T` never alters motor commands, heartbeats, watchdog kicks, ESC transitions, or the `i6300esb` `LOCK` bit, and adds no certification claim.
- **Non-destructive A/B bank flip and `/dev/shmem` boot-nonce check:** a 64-bit `boot_nonce` stored in BAR2 (`0x012000`) and volatile `/dev/shmem/tether_ktrace_nonce` separates a mid-boot driver restart (`slay devp-ivshmem` → **0 false autopsies**, prior frozen bank preserved; `results/blackbox-qemu.json` scenario 4) from a true VM reset (`active_bank ^= 1`, freezing the crashed `1.0 MiB` bank with **0 bytes copied**). On QMP `WATCHDOG`, `sim_bridge.py` non-destructively seals partial `16 KiB` `tracebuf_t` blocks (`_TRACECOOKIE`) and writes a QNX `traceprinter -f`-verified `.kev` capture (`exit 0`, **0** parse errors) plus a `HOST_BLACKBOX_AUTOPSY` record in **2.13–2.21 ms** decode (**2.64–2.90 ms** total, host clock; `results/blackbox-qemu.json` scenarios 1–3) during the 0.4 m/s safe descent while QNX is still rebooting. Post-reboot `devp-ivshmem -T` and `tetherctl autopsy` / `dump-kev` corroborate the same frozen bank across tier-3 modes #5 (`VCPU_STARVATION`), #6 (`SUPERVISOR_KILLED`), and #7 (`RESTART_STORM`).
- **`CLOCK-01` separation and empirical `PAUSE-01` closure:** guest `RDTSC` (`SYSPAGE_ENTRY(qtime)->cycles_per_sec`), guest `CLOCK_MONOTONIC`, and host monotonic timings are reported separately and never mixed (`CLOCK-01`). When a 1 ms poll arrives `≥ 5 ms` late (or on `tetherctl snap-pause`), a rate-limited (`≤ 1/s`) in-place scan of the active vCPU head buffers (**13.7–48.6 µs**, guest `CLOCK_MONOTONIC`, under the 60 µs budget) separates `HYPERVISOR_VCPU_STEAL` (**13.57–16.08 ms** single-step `RDTSC` jumps with **0** Ring-0 guest events under host Linux CFS contention) from `GUEST_PREEMPTION` (`results/blackbox-qemu.json` scenario 5). In 500 Hz A/B checks (`-T` off vs `-T` on, QEMU/KVM nested in WSL2), both ran at **499.83 answers/s** (`0.017 %` missed; echo p50 **2.01 ms** in both, p99 **3.05 ms** off vs **2.99 ms** on, guest clock; scenario 6).
- **Opt-in `LinkGuard` (`-H`/`-L`) and `SubTick` (`-S`, `LINKGUARD-01`):** `devp-ivshmem -H` attaches to HAM `CONDDEATH` (detaching cleanly on orderly `SIGTERM`), while `flightctl -L` uses `PROCMGR_EVENT_PATHSPACE` (zero-backoff reopen) and `kicker -L` transparently reopens `/dev/tether0`, cutting driver-crash `DATA_RESUMED` from `1,099 ms` to **`4 ms`** (guest clock) with **`0` ESC `SAFE` entries** (`max_stale_ms = 25.0 ms` host sim time; **`14.7°`** max tilt and **`0.0 m`** altitude sag under a `2.0 N` crosswind push). Opt-in `-S` switches the driver's single-thread `CLOCK_MONOTONIC` pulse to 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE` (`2.01x` tick rate), cutting guest echo p99 from `3.17 ms` to **`2.61 ms`** (`-560 µs`) and max tick lateness from `2.02 ms` to **`1.17 ms`** (`-42%`; `results/linkguard-qemu.json`).
