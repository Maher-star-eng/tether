**Tagline:** Two QNX 8.0 PCI drivers, three recovery tiers and a hardware watchdog keep a 500 Hz quadrotor alive through crashes, hangs and whole-OS freezes.

## Inspiration
Autonomous robots and spacecraft can't rely on software supervision alone. If a control process crashes, the OS can restart it. But if every CPU core stalls, or the supervisor itself dies, only a hardware watchdog and a safe physical fallback can save the vehicle. For the QNX Global Hackathon 2026 we built **TETHER**: an open-source, real-time QNX 8.0 control and fault-recovery stack paired with a MuJoCo quadrotor simulation, where every recovery claim is tested, including a 1,000-fault automated campaign.

## What it does
TETHER flies a simulated 1.0 kg quadrotor in a 500 Hz closed loop from a QNX 8.0 guest over shared memory, and survives faults in three tiers, plus an independent host-side ESC safe-state model:
- **Tier 1 (process crash / SEU bit-flip):** when `flightctl` crashes, or aborts on a golden-copy single-event-upset check, the QNX High Availability Manager (HAM) restarts it through `CONDDEATH` in **10.2 ms p50 / 11.8 ms p99** (`results/kh-qemu.json`, guest clock) while the ESC holds the last valid command.
- **Tier 2 (hang / CPU overrun):** a separate `kicker` process watches the controller's heartbeat and per-thread CPU use. After 300 ms of silence, or over 50 % CPU in a 1 s window, it requests safe state, kills the controller and allows a 286 ms grace window while HAM restarts it. Control comes back in the air after 100 fresh valid commands (200 ms) with tilt under 20°.
- **Tier 3 (whole-guest stall / kicker death / restart storm):** kicks stop. The host ESC starts a 0.4 m/s safe descent after 300 ms of command silence, and QEMU's Intel `i6300esb` watchdog bites at about 1.0 s (**995.6–1009.5 ms** over 20 runs, `results/wdt-qemu-x20.json`), emits a QMP `WATCHDOG` event and resets the VM. On reboot QNX reads `0x1200` from the reload register (**last reset: WATCHDOG**), waits for touchdown, re-arms after 200 commands and climbs back to 1 m.

*TETHER is an uncertified prototype: no ISO 26262, ASIL or DO-178C claim. All guest/VM timings are from **QEMU/KVM nested in WSL2** and are for comparison only.*

## How we built it
We wrote two QNX 8.0 PCI resource managers from scratch and built on QNX-native real-time and isolation features:
- **`wdt-i6300esb` (`/dev/wdt0`, mode `0600`):** maps BAR0 and the device's 4 KB PCIe ECAM page for `8086:25ab`, handles the `0x80`/`0x86` unlock sequence, caches and clears the `0x1200` boot-cause flag, and never disarms on close.
- **`devp-ivshmem` (`/dev/tether0`, mode `0660`):** maps BAR0 and the 4 MiB BAR2 shared memory of `1af4:1110`, polls the host's sequence counter on a 1 ms timer pulse, and offers copy-through `devctl`s so unprivileged clients never map physical memory (**499.8 answers/s**, **2.31 ms echo p99**, `results/devp-qemu.json`).
- **`flightctl` and `kicker`:** `flightctl` runs under `SCHED_SPORADIC` at 500 Hz (**0.07 % unanswered frames** in a 45 s hover, `results/fc-qemu-rerun.json`). Both drop root and lock `procmgr_ability()` (denying `IO`, `MEM_PHYS`, `INTERRUPT`, `SPAWN`); tests prove the controller gets `EPERM` on `ThreadCtl(_NTO_TCTL_IO)` and `EACCES` on `/dev/wdt0`.

## Challenges we ran into
- **Exact-width PCI config writes:** our watchdog at first never started. QEMU's model only acts on exact 16-bit (`0x60`) and 8-bit (`0x68`) config writes, and in our setup the `pci_device_cfg_wr8/16` path delivered 4-byte writes (`results/env06-cfg-width.json`). Mapping the device's ECAM page for exact-width stores fixed it, and became our QNX codelab, *"Why your QNX watchdog never fires"* (`codelab/`).
- **Sporadic replenishment limit:** several blocking `MsgSend` calls per 2 ms loop used up `sched_ss_max_repl = 4`, dropping 10.9 % of passes to background priority at 0.9 % CPU. Raising it to 32 cut that to **0.0 %** (`results/fc-sched-proof.json`).
- **Virtual-clock stalls and persistent shared memory:** QEMU's watchdog runs on the VM's virtual clock, so pausing QEMU from the host pauses the watchdog too. We built an in-guest stall tool instead (max-priority `SCHED_FIFO` loops pinned to every vCPU). We also found that host-backed shared-memory flags survive a VM reset, so `kicker` clears `safe_state_req` at boot while the host ESC still enforces touchdown.

## Accomplishments we're proud of
- **1,000-fault campaign (`results/campaign-1000.json`):** 1,000 of 1,000 injected faults (250 each of crash, hang, overrun and stall) recovered, and **no** crash, hang or overrun ever escalated to a watchdog bite.
- **Driver reliability:** 20 of 20 unattended runs for both drivers, 3 of 3 end-to-end demo runs in a row (`results/demo-qemu-1..3.json`), and 1,649 host C checks + 206 Python tests (plus 12 numpy predictor tests), and 146 of 146 deliberate breakages caught when last counted.
- **30-minute fault-free hover** with 0 false recoveries, restarts or watchdog events (`results/flight30-qemu.json`), and a 1 kHz wake-up latency study over 6 load conditions (`results/tether-latency.json`).
- **AI warns, hardware decides:** an optional SOFIE network (`flightctl-ai`) exported from ROOT (`kNoWeightFile`) runs inside QNX in **205–223 ns** (12 inputs, `SOFIE-03`) to **412–426 ns** (24 inputs with 5-window slopes, `SOFIE-04`) of guest thread CPU time per 10 ms window. On 100 held-out step faults (`results/sofie-predictor.json`), the 12-input model warned on 25/25 CPU overruns a median 1.15 s before the kicker (AUC 0.995), matching a simple CPU threshold and giving 0/25 warnings on sudden hangs or stalls. Adding 2–6 s gradual `creep-overrun` and `creep-stall` ramps across a 200-fault held-out campaign (200/200 passed, `results/campaign-mix-200-17.json`, `results/sofie-predictor-04.json`), the 24-input model reached window AUC **0.876** (vs **0.719** CPU threshold and **0.653** 5-window CPU slope) and warned on **50/50** gradual overruns (**3.49 s** before the kicker) and **50/50** gradual guest stalls a median **2.94 s** before QMP `WATCHDOG` (where the CPU threshold caught 0/50). Honestly reported under our pre-registered rule (`mlp_better_than_both_baselines: false`): it trades off **654 false warnings/h** against the CPU threshold's **0/h** (and 25,090/h for the CPU-slope rule) and still cannot foresee sudden freezes — which is why it stays advisory only and never actuates.
- **Easy to verify:** judges can run `./tether judge` on Linux or WSL2 without the QNX SDP or QEMU.

## What we learned
QNX 8.0's HAM has a 1 s minimum heartbeat (`HAMHBEATMIN`), and in simulation a 2 N lateral push flips a frozen quadrotor within 1 s (53° tilt at 500 ms; `docs/safety.md`). A 1 s watchdog alone would be too slow for that case. Adding a 300 ms user-space health check and an independent 300 ms host timeout, on top of HAM's fast `CONDDEATH` restart, brings the worst-case safe-descent start to about 301 ms, under the 500 ms push limit, with the hardware watchdog kept as the last resort. We also learned that a non-root process needs `PROCMGR_AID_CONNECTION` to pulse another user's channel.

## What's next
Running the drivers on real x86_64 hardware, getting the codelab merged, and cutting the 24-input SOFIE predictor's false-warning rate during normal flight without losing its 2.94 s lead on gradual guest stalls.

## Built with
qnx-sdp-8.0, c, python, mujoco, qemu, kvm, pci-ecam, ivshmem, i6300esb, qnx-ham, sched-sporadic, slog2, root-sofie
