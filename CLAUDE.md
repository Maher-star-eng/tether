# TETHER: project brief for Claude Code

> **The full A-to-Z plan is in `docs/TETHER_PLAN.md`. Read it before the first session.** If the two files disagree, stop and ask Maher.

> **A real-time robot that survives its own crash.** Two new QNX 8.0 PCI drivers tie a QNX flight
> controller to a MuJoCo simulation, with a hardware watchdog that catches it when the software falls.

- QNX Global Hackathon 2026. Category: **Low-level Software**.
- Bonus target: **Best use of QNX-specific Technologies** (the codelab is the secondary shot).
- **Submit Dec 14.** The official close is Dec 15, 2:00 PM ET.

---

## 1. Hard constraints
- **Zero budget, except Google Ultra credits.** No spending of Maher's own money. Credits included in Maher's Google Ultra subscription (for example Google Cloud credits) may be used; stop and ask before anything could bill beyond those credits. QEMU/KVM only (x86_64, q35; host is Ubuntu 24.04 under WSL2 with nested KVM, `docs/decisions.md` ENV-02), no hardware.
- **QNX SDP 8.0** under the QNX Everywhere non-commercial licence. Never commit SDP files or the licence. Never put the SDP in CI.
- **Public open-source repo** (Apache-2.0) with build/run instructions and a demo video under 3 minutes.
- **Space story:** use public LRO/CRaTER event rates and a *standard threshold detector only*. No private research method goes in this repo.
- **All timing numbers are VM numbers.** Label them "QEMU/KVM nested in WSL2", and report comparisons rather than absolute "µs-precise" claims.
- **Scope is frozen** (see §9). A finished MVP beats more features.

---

## 2. Verified facts
Source: QEMU master as of 2026-11-23. Recheck on the installed QEMU version and record the result in `docs/decisions.md`.

### Intel 6300ESB watchdog: `-device i6300esb` (PCI 8086:25ab)
- **PCI config space**
  - `0x60` CONFIG (16-bit):
    - bit 2: clock scale (1 = 1 MHz, 0 = 1 kHz)
    - bit 5: **disables** reboot (0 means reboot is enabled)
    - bits 0–1: stage-1 interrupt type
  - `0x68` LOCK (8-bit):
    - bit 0: lock (nowayout)
    - bit 1: enable
    - bit 2: free-run
- **BAR0 MMIO:** `0x00` timer1 preload, `0x04` timer2 preload, `0x08` GINTSR, `0x0c` reload.
- **Unlock and kick**
  - To unlock, write `0x80` then `0x86` to `0x0c`. The **next** write is accepted, then the register re-locks.
  - Preload writes also need the unlock.
  - Kick = unlock, then write bit 8 (`0x100`) to `0x0c`.
  - Bit 9 (`0x200`) clears the previous-reboot flag.
- **Timeout per stage**
  - 1 MHz scale: preload × 32 × 30 ns, so preload ≈ µs.
  - 1 kHz scale: preload × 32768 × 30 ns, so preload ≈ ms.
  - Each stage is 20-bit. A bite happens after **stage 1 + stage 2**.
- **Stage-1 interrupt is NOT implemented** (QEMU only prints a message).
- **Stage-2 expiry** runs the global watchdog action, which by default resets the whole VM. Every action first emits a QMP **`WATCHDOG`** event.
- **After a watchdog reset**, reading `0x0c` returns `0x1200`. This is the previous-reboot flag, used for boot-cause reporting.
- **Consequence for the design:**
  - crash or hang → HAM restarts the controller (ms; the guest stays up);
  - whole-system stall → watchdog bite → VM reset (seconds);
  - the host puts the plant in a safe state as soon as it sees the QMP `WATCHDOG` event.

### ivshmem: `-device ivshmem-doorbell` / `ivshmem-plain` (PCI 1af4:1110)
- **BAR0 registers:** `0x00` INTRMASK, `0x04` INTRSTATUS, `0x08` IVPOSITION, `0x0c` DOORBELL.
- **BAR1:** MSI-X (doorbell device only). **BAR2:** shared memory.
- **ivshmem-doorbell ALWAYS uses MSI-X.** There is no `msi=off`; INTx exists only for a device without MSI-X. Doorbell interrupts therefore need **MSI-X working in the QNX 8.0 guest**, which is not publicly proven.
- **Fallback that always works:** `ivshmem-plain`, plus a 1 kHz QNX timer pulse that polls a sequence counter in BAR2. **This is the design now** (kill test (b), `docs/decisions.md` GATE-01): host frames at 500 Hz, the guest polls every 1 ms and computes only on a new frame.
- **Host setup**
  - Doorbell:
    ```
    ivshmem-server -S /tmp/tether.sock -M tether -l 4M -n 1
    ... -chardev socket,path=/tmp/tether.sock,id=ivsh -device ivshmem-doorbell,chardev=ivsh,vectors=1
    ```
  - Plain:
    ```
    ... -object memory-backend-file,id=hm,share=on,mem-path=/dev/shm/tether,size=4M -device ivshmem-plain,memdev=hm
    ```

### QNX 8.0
- No ISRs. Use `InterruptAttachEvent()` (delivering a pulse) or `InterruptAttachThread()`.
- HAM exists: `ham`, `hamctrl`, and the HAM API (death condition, heartbeat-missed condition, restart action).
- APS is gone. Use `SCHED_SPORADIC` plus per-thread CPU-time clocks.
- PCI server API: `pci_device_find`, `pci_device_attach`, `pci_device_read_ba`, `pci_device_read_irq`. Enable MSI/MSI-X with `pci_device_cfg_cap_enable()` *before* reading the IRQ. Verify vector numbering in the 8.0 docs.
- Build the image with `mkqnximage --type=qemu --arch=x86_64`. Prefer a **headless** image: Screen has a known issue on hosts with more than 32 GB of RAM.

### QEMU command-line essentials
```
-enable-kvm -machine q35 -cpu host -smp 2
-device i6300esb -watchdog-action reset        # or: -action watchdog=reset (QEMU >= 6.0)
-qmp unix:/tmp/tether-qmp.sock,server=on,wait=off
```

---

## 3. Architecture
```
 Host (Ubuntu 24.04 on WSL2 + nested KVM)          QNX 8.0 guest (QEMU q35, x86_64)
 ┌─────────────────────────────┐                  ┌──────────────────────────────────────────┐
 │ MuJoCo plant (quad or ROV)  │◄─ BAR2 shm ─────►│ devp-ivshmem  → /dev/tether0 (resmgr)    │
 │  + ESC safe-state model     │   (ABI: §5)      │   devctl: WAIT_FRAME, RING, STATS        │
 │ tether-bridge (host side)   │── doorbell/poll ►│ flightctl  SCHED_SPORADIC, 500 Hz loop   │
 │ QMP listener (WATCHDOG evt) │                  │   heartbeat → HAM + kicker               │
 │ fault orchestrator (SSH/QMP)│                  │ kicker  kicks ONLY while ctl is healthy  │
 │ dashboard (scope, histo,    │                  │ wdt-i6300esb → /dev/wdt0 (resmgr)        │
 │  deadline misses, SEU feed) │                  │   devctl: SET_TIMEOUT, KICK, STATUS,     │
 └──────────────┬──────────────┘                  │           BOOT_CAUSE (only kicker opens) │
                │ QMP WATCHDOG                     │ HAM: restart flightctl (death/heartbeat) │
 ┌──────────────┴──────────────┐                  │ seu-inject (CRaTER-rate fault schedule)  │
 │ QEMU i6300esb → VM reset    │◄─ MMIO kicks ────│ tracelogger → System Profiler            │
 └─────────────────────────────┘                  └──────────────────────────────────────────┘
```

---

## 4. Repo layout
```
drivers/wdt-i6300esb/   drivers/devp-ivshmem/   include/ (tether_bridge.h, devctl headers)
apps/flightctl/   apps/kicker/   apps/seu-inject/   ham/ (config)
host/sim/   host/bridge/   host/dashboard/   host/qmp/
tools/campaign/   tools/latency/   scripts/ (run-qemu.sh, build-image.sh)
docs/ (architecture, decisions.md, bridge-abi.md, methodology, safety one-pager)
codelab/ (qnx/codelabs markdown template format)   results/ (committed JSON + plots)
tether (CLI: build | run | demo | judge)   VERSIONS.md   LICENSE
```

---

## 5. Conventions (from day 1; these make later work almost free)
1. **One structured event log.** Use JSON Lines with the fields `{t_mono_ns, src, event, fault_id, tier, ...}`. The guest emits events over the bridge or serial; the host emits them directly. Every injected fault carries a `fault_id` through detection, reaction and recovery.
2. **`trace_logf()` markers** go at the same points as the events, so System Profiler lines up with the plots.
3. **Versioned bridge ABI** in `include/tether_bridge.h`: magic, version, seq counters, state block, command block, heartbeat counter, and a `safe_state_req` flag. Keep a Python mirror in `host/bridge/`.
4. **The kicker is a separate process.** Only the kicker's user can open `/dev/wdt0`. The controller drops abilities after init, and a test proves the controller gets `EPERM`.
5. **Fault injection** goes through a QNX message-passing command endpoint, plus a host orchestrator over SSH/QMP. The orchestrator lives on the **host**, so it survives guest resets.
6. **Config in YAML with a seed.** Record the QEMU, MuJoCo and SDP versions in every results JSON.
7. **Every hardware assumption** goes into `docs/decisions.md` with its source (QEMU file and line, or a QNX doc). Never invent register semantics.
8. **Log predictor features from day 1**, per 10 ms window, so the fault campaign produces SOFIE training data for free:
   - runtime overrun ratio (per-thread CPU clock vs budget)
   - sporadic-server budget exhaustion and replenishment counts
   - bridge round-trip latency
   - doorbell/poll inter-arrival jitter
   - SEU-detector count

---

## 6. Milestones and gates
| Date | Work | Exit check |
|---|---|---|
| Nov 23–25 | Ubuntu 24.04 under WSL2 (nested KVM), SDP 8.0, headless image, `scripts/run-qemu.sh` with both devices + QMP | `pci-tool` lists 8086:25ab and 1af4:1110; guest reads bytes the host wrote into BAR2 |
| **Nov 28: KILL TEST** | (a) enable i6300esb, don't kick → QMP `WATCHDOG` + VM reset → `0x0c` reads `0x1200` after reboot. (b) 1 kHz host↔guest exchange through BAR2 by polling. (c) *Nice-to-have:* MSI-X doorbell → pulse | (a) or (b) fails → fall back to **RadGuard-RT** (Robotics & Medical). (c) fails → keep the polling design and don't fight it |
| Nov 28–29 | `wdt-i6300esb` resmgr + tests; codelab draft written while building | `/dev/wdt0` passes tests |
| Nov 29–30 | `devp-ivshmem` resmgr + bridge ABI + host bridge | 500 Hz exchange (GATE-01) plus latency histogram |
| Dec 1–3 | MuJoCo plant + `flightctl`. If a quadrotor hover isn't stable after 1 day, switch to an ROV depth-hold plant | Stable closed loop from QNX |
| Dec 6–8 | HAM, health-gated kicking, fault injection, SEU scheduler | **GATE Dec 8** (moved from Dec 5, `docs/decisions.md` SCHED-04): crash → HAM restart, and stall → bite → safe descent → reboot → resume, reproducibly |
| Dec 6–9 | Evidence: fault campaign, latency tool, boot-cause, least-privilege test | Results JSON + plots committed |
| Dec 9–10 | Safety one-pager (FTTI from measured numbers), judge mode | `./tether judge` works from a clean checkout |
| Dec 10–11 | Video (< 2:55) | Final cut |
| Dec 11–12 | README (For-judges table, QNX-tech table, diagram, GIF), codelab final | Codelab PR already open (Dec 10, REPO-01); **Devpost draft saved Dec 12** |
| Dec 13–14 | Buffer → **submit Dec 14** | Done |

**Re-plan (SCHED-04):** the driver and controller rows above slipped because QNX arrived on Dec 1–2. The dated work order up to the Dec 8 gate is in `docs/decisions.md` SCHED-04; the repo goes public and the codelab PR opens on Dec 10 (REPO-01).

**If the Dec 8 gate fails** (it may slip to Dec 10 at the latest; `docs/decisions.md` SCHED-07): cut down to the fault campaign (200-fault version), judge mode, the README, the video, the Devpost submission and the codelab PR. Drop everything else, SOFIE included.

---

## 7. MVP definition of done
- `wdt-i6300esb`:
  - PCI discovery and config-space enable;
  - unlock/kick/preload sequences;
  - devctls SET_TIMEOUT, KICK, GET_STATUS and GET_BOOT_CAUSE;
  - slog2 logging.
- `devp-ivshmem`: maps BAR0 and BAR2; WAIT_FRAME/RING/STATS devctls; doorbell over MSI-X if (c) passed, otherwise timer polling.
- `flightctl` + `kicker` + HAM config: kicks are withheld when the heartbeat is stale or the runtime budget is blown.
- Host: plant, ESC safe-state model, QMP listener, dashboard.
- **One scripted demo:** fly → crash (HAM restart) → hang (HAM restart) → stall (bite) → safe descent → reboot → "last reset: WATCHDOG" → resume.

---

## 8. Additions (only after the Dec 8 gate)
- **Fault campaign:** 1,000 faults across 4 classes. Report p50/p99/max **per tier**, define endpoints precisely, and add a rule-of-three bound.
- **`tether-latency`:** cyclictest-style, measured idle, under host stress and under guest stress.
- **Safety one-pager:** a 10-row FMEA-lite table, an FTTI budget (FDTI + FRTI < FTTI, with FTTI derived in MuJoCo), and an explicit "not certified" note.
- **Judge mode** and pinned versions.
- **README:** For-judges table, a QNX-technologies table (API → file → test → trace), a Mermaid diagram and a 10-second bite GIF.
- **Codelab:** about the watchdog, built on the ENV-06 finding; working title "Why your QNX watchdog never fires" (`docs/decisions.md` CODELAB-01). Use the qnx/codelabs template, open a proposal issue, then the PR.
- **SOFIE deadline-miss predictor ("AI warns, hardware decides"). APPROVED as a gated stretch.**
  - **Pre-check (optional, ≤ 45 min, any evening after the Nov 28 gate; compile only, no training, no integration):**
    1. Use your existing ROOT dev build of master.
    2. Generate a header for a dummy 8→16→1 MLP.
    3. `grep` it for `SOFIE_common.hxx`, which **must be absent**.
    4. Compile it with `qcc` for x86_64 QNX against your own column-major `extern "C" sgemm_`.
  - **Go/no-go on Dec 8:** build it only if the full demo works end to end by then. Time-box it to **4–5 h**.
  - **Build:**
    - `Options::kNoWeightFile` (weights embedded in the header);
    - construct the Session **once** before the RT loop, then call `doInfer()` with caller-owned buffers (no heap allocation per cycle);
    - train on the campaign logs on the host (PyTorch → ONNX → SOFIE).
  - **Report** precision, recall and median lead time over the watchdog on a held-out campaign, plus inference time from a per-thread CPU clock.
  - **Advisory only.** It shows on the dashboard and **never actuates**. The hardware watchdog alone decides.
  - **Kill it** if the header doesn't build on QNX within 2 h or if AUC < 0.7. Drop it silently.

---

## 9. Do NOT add
- aarch64 runtime bring-up (a cross-compile target is OK)
- MuJoCo in the browser
- ROS 2 / Gazebo / Webots adapters
- Docker / devcontainer
- QNX SDP in CI
- a full secpol policy
- ISO 26262 / ASIL compliance claims
- an arXiv paper
- any AI that actuates
- extra devices
- Community Choice campaigning beyond one post

---

## 10. Working agreement for Claude Code sessions
- Small, verified steps. Run on QEMU, and paste real output into `results/` or `docs/decisions.md`.
- When hardware behaviour is unclear, read the QEMU model source first (`hw/watchdog/wdt_i6300esb.c`, `hw/misc/ivshmem-pci.c`), then the Linux driver for reference.
- Don't widen scope. If a task isn't in §6–§8, ask before doing it.
