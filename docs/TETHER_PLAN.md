# TETHER: Master Plan, A to Z
**Version:** 2026-11-23 (schedule change 2026-11-24: environment milestone extended to Nov 25, kill test moved to Nov 26; see `docs/decisions.md` SCHED-01; schedule change 2026-11-27: kill test moved to Nov 28, see SCHED-02) · **Owner:** Maher · **Audience:** Claude Code, plus Maher as reviewer
**Put this file at:** `docs/TETHER_PLAN.md`. Keep `CLAUDE.md` in the repo root; it is the short brief.

> **TETHER: a real-time robot that survives its own crash.** Two new QNX 8.0 PCI drivers tie a QNX
> flight controller to a MuJoCo simulation. A hardware watchdog catches the system when the software falls.

---

## 0. How to use this file
- Read the whole file before the first session. Re-read Part D (timeline) and Part G (rules) at the start of every session.
- Parts A–C are the *what* and *why*. Part D is the *when*. Parts E–F cover risk and submission. Part G holds the rules. Part H has the prompts.
- If this file and `CLAUDE.md` disagree, **stop and ask Maher**.
- Mark anything unverified as **VERIFY**. Record verified facts in `docs/decisions.md` with their source.

---

# PART A: The hackathon

### A1. What it is
- **QNX Global Hackathon 2026:** QNX's first global, online hackathon. QNX is a division of BlackBerry.
- Runs on Devpost: <https://qnx.devpost.com/>. Rules: <https://qnx.devpost.com/rules>.
- Entrants build on **QNX SDP 8.0**, which is free under the **QNX Everywhere** non-commercial licence.
- **No hardware is required:** QEMU targets are explicitly accepted.
- About **2,280 registered participants** (Devpost, 23 Nov 2026).

### A2. Key dates
| Event | Date and time |
|---|---|
| Opened | 2 Nov 2026 |
| **Submission deadline** | **15 Dec 2026, 2:00 PM ET (9:00 PM Cairo)** |
| **Our submission target** | **14 Dec 2026**, with a Devpost draft saved by **12 Dec** |
| Judging and public vote | 15–29 Jan 2027 |
| Winners | Around 4 Feb 2027 |

Nothing can be edited after the deadline.

### A3. Eligibility and rules that matter
- **Eligibility:** age 18+; individuals, teams or organisations.
- **Excluded places:** Brazil, Russia, Crimea, Cuba, Iran, North Korea and other OFAC-sanctioned places. Egypt is **not** excluded.
- **New work only:** the project must be new, or significantly updated, between 2 Nov and 15 Dec 2026.
- **Licences:** open-source licences must be respected, and any third-party SDK, API or data must be authorised.
- **AI tools are allowed.** There is no ban, limit or disclosure rule. The submission must be the entrant's **original work product**.

### A4. Categories (exactly one per submission)
1. Robotics & Medical: real-time applications where timing, safety or reliability is critical.
2. Automotive & Mobility.
3. **Low-level Software: board support components or device drivers built with the QNX Driver Development Kit. ← TETHER**
4. Developer Tooling & Host Tools.
5. Open-Source Contribution & Ports.

### A5. Prizes and stacking
| Prize | Cash and extras | Winners |
|---|---|---|
| Grand Prize (picked from all submissions) | $10,000, a podcast episode and a coffee chat with the QNX CEO | 1 |
| Category winner | $4,000 and a coffee chat with a senior executive | 5 (one per category) |
| Category runner-up | $2,000 | 5 |
| Honourable mention | $1,000 | 3 |
| Best Codelab / Tutorial (bonus) | $3,500 | 1 |
| **Best use of QNX-specific Technologies (bonus)** | $3,500 | 1 |
| Community Choice (public vote) | Feature and swag, no cash | 1 |

**Stacking:** a project can win one **Overall** prize, one **Bonus** prize and Community Choice. The maximum is **$13,500**.
**Our targets:** the Grand Prize or the Low-level winner, plus the **QNX-specific Technologies** bonus. The codelab is a second shot.

### A6. Judging
- **Stage 1 (pass/fail):** the project fits the theme and uses QNX 8.0.
- **Stage 2: four equally weighted criteria.**
  1. **Technological Implementation:** how well it is built and how effectively it uses QNX 8.0, with real engineering effort. *This criterion breaks ties.*
  2. **Design:** a complete, coherent product experience, not just a proof of concept.
  3. **Potential Impact:** a credible case for a real problem in a market QNX serves, and why a real-time foundation fits.
  4. **Innovation & AI Creativity:** a creative, non-obvious use of QNX and real understanding of the problem space.
- **The QNX-specific bonus** rewards creative, impactful or sophisticated use of QNX's own capabilities: message passing, resource managers, the microkernel, startup and boot customisation, real-time services and security policies.
- **How judges read entries:**
  - They may decide from the **text, images and video alone**.
  - They may use **automated AI-driven analysis**.
  - They stop watching the video at 3:00.

  So the README and the Devpost text must be scannable and complete.
- **The panel is engineering-heavy:**
  - QNX VP Engineering Middleware
  - Senior Director of Open Source Engineering
  - Senior systems developers
  - Product and developer-ecosystem directors
  - The developer-relations manager who merges github.com/qnx/codelabs

### A7. Submission requirements (checklist)
- [ ] A working project that runs on or targets QNX 8.0 (QEMU is fine).
- [ ] A public open-source repo with a detectable **LICENSE** (Apache-2.0), plus build and run instructions.
- [ ] A demo video **under 3 minutes** on YouTube (aim for 2:55 or less).
- [ ] The Devpost write-up, with the category set to **Low-level Software**.
- [ ] The codelab URL in its dedicated form field, for the codelab bonus.

### A8. What QNX judges rewarded before
This format has no previous edition. At QNX's earlier student-hackathon challenges, judges praised:
- end-to-end **completeness and polish**
- **architecture documentation**
- **real use of RTOS features** (thread priorities, multiple sensors)
- hardware with **no existing sample code**
- **commercial thinking**

No winner so far has been a pure driver or BSP project. That is why TETHER wraps its drivers in a full product.

### A9. Competitive landscape (public Low-level repos, cloned 23 Nov 2026)
| Rival | Started | State | Threat |
|---|---|---|---|
| qnx-ctucanfd | 3 Nov | v0.2.0; 41/41 end-to-end tests; video; hosted codelab; "For judges" table; supervisor restart | Most polished entry; Low-level winner and codelab rival |
| qnx-hotswap | 8 Nov | 10 runs per scenario; 1 kHz client; 76 µs median driver switch; rollback; `EPERM` test | **Main QNX-specific bonus rival** |
| Passerelle | 11 Nov | virtio-9p/virtiofs; 161 commits; many features still "target" | Broad utility |
| Toile | — | virtio-gpu: test pattern shows; opening the device crashes; Screen blocked | QNX-specific bonus rival if it finishes |
| qnx-edu-kit | 3 Nov | PCI "edu" codelab-first lab; 169 tests; video | Codelab rival |

**Lesson:** rigour (repeated-run results, videos, codelabs, judge tables) is the minimum, not an edge. TETHER's edges are:
- a **physical on-screen consequence**
- **two independent safety layers**, one of them hardware
- the **space story**
- a **safety argument backed by measured numbers**

---

# PART B: The project

### B1. Story (use this wording everywhere)
**Problem:**
- Drones, ROVs, surgical robots and vehicle controllers fail dangerously when the control computer hangs.
- Real products put an **independent hardware watchdog** under the controller and prove it on hardware-in-the-loop (HIL) rigs that cost thousands.
- Those safety paths are the hardest thing to test **before hardware exists**.

**TETHER:** a free, laptop-only HIL rig built from stock QEMU devices. It has real QNX drivers, real fault containment, and a physical plant you can watch fall and recover.

**Market fit:** QNX itself is pushing "shift-left" testing, for example QNX Cabin for Cloud and the QNX OS 8.0 AMI on AWS Graviton. Use this as *framing only*: TETHER does not run on AWS.

**Space angle:** the injected faults are radiation-induced single-event upsets (SEUs). They are scheduled from **public** NASA LRO/CRaTER event rates using a **standard threshold detector**. Maher's private research method must **never** appear in the repo.

### B2. Why QNX and real time
- The microkernel runs each driver, the controller and the kicker as separate, restartable processes, so a crash stays inside one process.
- **HAM** restarts a failed process in milliseconds.
- **SCHED_SPORADIC** caps the controller's CPU budget.
- The **hardware watchdog** is independent of all software, so it is the last line of defence.

### B3. Why this watchdog device
- QEMU's **i6300esb** is the only watchdog model QEMU offers on non-x86 virtual machines. Jan Kiszka (Siemens) made this point in a September 2026 Linux patch.
- In 2022, QEMU's Arm maintainer declined a dedicated Arm watchdog for `virt` and pointed to this PCI model instead.
- **QNX has no driver for it.** QNX's `wdtkick` takes a fixed physical address; it cannot do PCI discovery or the config-space enable and lock.

### B4. Deliverable 1: `wdt-i6300esb` (new driver)
- **Device:** PCI 8086:25ab (`-device i6300esb`).
- **Resource manager path:** `/dev/wdt0`.
- **Discovery:** PCI server (`pci_device_find` → `pci_device_attach` → `pci_device_read_ba`).
- **Map BAR0** with `mmap_device_memory` (`PROT_NOCACHE`), after `ThreadCtl(_NTO_TCTL_IO)`.
- **Config space:**
  - CONFIG 0x60 (16-bit): bit 2 = clock scale (1 = 1 MHz); bit 5 must stay **0** so reboot is enabled; bits 0–1 = interrupt type.
  - LOCK 0x68 (8-bit): bit 1 = enable, bit 0 = lock (nowayout; **don't set it during development**), bit 2 = free-run.
- **MMIO registers:** 0x00 timer1 preload, 0x04 timer2 preload, 0x08 interrupt status, 0x0c reload.
- **Unlock:** write 0x80 then 0x86 to 0x0c. The **next** write is accepted, then the register locks again.
  - Preload writes need the unlock.
  - **Kick** = unlock, then write 0x100.
  - **Clear the boot flag** = unlock, then write 0x200.
- **Timeout per stage:**
  - 1 MHz scale: preload × 32 × 30 ns, so preload ≈ µs.
  - 1 kHz scale: preload × 32768 × 30 ns.
  - Preloads are 20-bit.
  - Bite = stage 1 + stage 2.
- **Stage-1 interrupt is not implemented in QEMU.** At stage-2 expiry QEMU sends the QMP event `{"event":"WATCHDOG","data":{"action":"reset"}}`, then runs the global action (default: reset the VM).
- **Boot cause:** after a watchdog reset, reading 0x0c returns **0x1200**.
- **devctl API** (`include/tether_devctl.h`, QNX `<devctl.h>` macros, `_DCMD_MISC` class):

  | devctl | Direction | Purpose |
  |---|---|---|
  | `WDT_SET_TIMEOUT` | to device | Stage 1 and stage 2 timeouts in µs (validated against limits) |
  | `WDT_KICK` | none | Reload |
  | `WDT_GET_STATUS` | from device | enabled, timeouts, kicks so far, last-kick time |
  | `WDT_GET_BOOT_CAUSE` | from device | WATCHDOG or NORMAL (0x1200 flag), then clear it |
  | `WDT_ENABLE` / `WDT_DISABLE` | to device | Development only; refused once locked |

- **Permissions:** the device node is owned by the kicker's user and group, so only the kicker can open it (Part C, item 8).
- **Logging:** slog2 for start-up, kicks (rate-limited), timeouts and boot cause.

### B5. Deliverable 2: `devp-ivshmem` (new driver)
- **Device:** PCI 1af4:1110.
- **Resource manager path:** `/dev/tether0`.
- **BARs:** BAR0 registers (0x00 interrupt mask, 0x04 interrupt status, 0x08 IVPosition, 0x0c doorbell), BAR1 MSI-X table (doorbell device only), BAR2 shared memory.
- **Transport modes (same ABI for both):**
  1. **Polling (MVP, always works):** `ivshmem-plain`. A 1 kHz QNX timer pulse polls a sequence counter in BAR2. Kill test (b) settled the rate: host frames at 500 Hz, and the guest computes only on a new frame (`docs/decisions.md` GATE-01).
  2. **Doorbell (upgrade, only if the Nov 28 test (c) passes):** `ivshmem-doorbell` **always uses MSI-X**; there is no `msi=off`. Enable MSI-X with `pci_device_cfg_cap_enable()`, then `InterruptAttachEvent()` → pulse.
- **devctl API:**

  | devctl | Direction | Purpose |
  |---|---|---|
  | `TETHER_WAIT_FRAME` | from device | Block until a new host frame arrives (sequence number advanced); return the sequence |
  | `TETHER_RING` | to device | Signal the host (doorbell mode) or bump the guest sequence (polling mode) |
  | `TETHER_GET_STATS` | from device | Frames, misses, inter-arrival jitter histogram, mode |

- The client maps BAR2 through the driver. Hand out an `mmap`-able shared-memory object, or copy through `read`/`write`; **VERIFY** the simplest correct QNX way and record it.

### B6. Bridge ABI: `include/tether_bridge.h` (versioned; Python mirror in `host/bridge/abi.py`)
```c
#define TETHER_MAGIC 0x54455448u /* "TETH" */
#define TETHER_ABI_VERSION 1
struct tether_hdr   { uint32_t magic, version; uint64_t host_seq, guest_seq; uint32_t flags; /* bit0 safe_state_req */ };
struct tether_state { uint64_t sim_time_ns; float pos[3], vel[3], quat[4], omega[3]; };          /* host → guest */
struct tether_cmd   { uint64_t guest_mono_ns; float motor[4]; uint32_t heartbeat; };              /* guest → host */
struct tether_sync  { uint64_t guest_mono_ns; uint64_t host_echo_ns; };                           /* time alignment */
struct tether_evring{ uint32_t head, tail; uint8_t buf[64*1024]; };                               /* guest JSONL events → host */
```
- Fixed offsets, with `_Static_assert` on every size.
- Seqlock rule: the writer bumps the sequence, writes, then bumps it again; the reader retries on an odd value or a change.
- **Guest events go through `tether_evring`** so the host logs them in real time and they survive guest resets.

### B7. Other components
**Guest side (QNX):**
- **`flightctl`:**
  - hover controller (PID first; LQR only if time allows)
  - `SCHED_SPORADIC` (VERIFY the parameter names in the 8.0 docs: low priority, replenishment period, initial budget, max replenishments)
  - per-thread CPU-time clock budget monitor
  - heartbeats to the kicker (QNX message passing or pulses) and to HAM
- **`kicker`:** a separate process. It owns `/dev/wdt0` and kicks **only while** `flightctl`'s heartbeat is fresh **and** its runtime budget is met. Its priority sits above the controller and below the hog used in tier-3 tests.
- **HAM config (`ham/`):** a process-death condition and a missed-heartbeat condition on `flightctl`, each with a restart action. VERIFY the exact API names in the 8.0 HAM docs (e.g. `ham_attach`, `ham_condition`, `ham_action_restart`, `ham_heartbeat`).
- **`seu-inject`:**
  - reads a schedule (YAML + seed) derived from public CRaTER rates
  - flips bits in a designated `flightctl` state block through a QNX message-passing command endpoint
  - fault classes: crash (SIGSEGV/SIGKILL), hang, whole-system stall (a CPU hog above the kicker's priority), SEU
- **tracelogger:** `trace_logf()` user events at every fault, detection, reaction and recovery point.

**Host side:**
- **`host/sim`:** MuJoCo quadrotor at a fixed physics step. Use a ready quadrotor model if one is available (VERIFY); otherwise build a simple 4-rotor body. **If hover isn't stable after 1 day, switch to an ROV depth-hold plant.**
- **`host/bridge`:** maps `/dev/shm/tether` and runs the seqlock read/write. In doorbell mode it also acts as an ivshmem peer client (receiving fds over SCM_RIGHTS).
- **`host/qmp`:** listens on the QMP socket. On `WATCHDOG` it sets ESC safe state immediately (level, then descend) and logs the event.
- **`tools/campaign`:** the host-side fault orchestrator (SSH + QMP); it survives guest resets.
- **`host/dashboard`:**
  - scope-style 500 Hz trace (GATE-01)
  - jitter histogram and deadline-miss counter
  - SEU and fault events
  - tier and recovery-time display
  - "last reset: WATCHDOG" banner

### B8. Architecture
```
 Host (Ubuntu/WSL2 + nested KVM)        QEMU devices                 QNX 8.0 guest
 MuJoCo plant ⇄ Bridge  ⇄────────────── ivshmem (BAR2) ⇄──────────── devp-ivshmem (/dev/tether0)  [NEW]
 Dashboard, Fault orchestrator                                        flightctl (SCHED_SPORADIC)
                                                                         │ heartbeat
                                                                      kicker (kicks only if healthy)
 QMP listener ◄── WATCHDOG event ─────── i6300esb ◄── MMIO kicks ──── wdt-i6300esb (/dev/wdt0)    [NEW]
   └─► ESC safe-state model                                           HAM (restarts flightctl)
                                                                      seu-inject, tracelogger
```

### B9. Recovery tiers
| Fault class | Detected by | Reaction | Tier and expected recovery |
|---|---|---|---|
| Controller crash | HAM process-death condition | Restart `flightctl`; the plant holds the last safe command | Tier 1, ms |
| Controller hang or overrun | HAM missed heartbeat; runtime budget | Restart `flightctl` | Tier 2, ms |
| Whole-system stall | Hardware watchdog (stage 1 + 2) | QMP `WATCHDOG` → host safe state → VM reset → "last reset: WATCHDOG" → resume | Tier 3, seconds; safe descent |
| SEU bit flip | Sanity checks, then whichever tier it reaches | Per tier | Measured per tier |

### B10. Demo storyboard (≤ 2:55)
1. **0:00–0:15:** cold open. The drone hovers, the controller is killed with no protection, and the drone tumbles.
2. **0:15–0:35:** title and architecture. Two new QNX 8.0 drivers, one physics world.
3. **0:35–1:05:** proof it is real. `pci-tool`, the drivers starting, `/dev/tether0` and `/dev/wdt0`, a live 500 Hz scope.
4. **1:05–1:35:** tiers 1 and 2. A CRaTER-rate SEU crashes the controller, HAM restarts it in ms, and the drone barely wobbles.
5. **1:35–2:05:** tier 3. The system stalls, the watchdog counts down, the motors go safe and the drone descends. The VM reboots, shows "last reset: WATCHDOG", and hover resumes.
6. **2:05–2:25:** the numbers. Campaign results, latency under load, a System Profiler timeline. If SOFIE ships: "AI warns, hardware decides".
7. **2:25–2:45:** the codelab, the QNX technologies table, judge mode.
8. **2:45–2:58:** impact and the line "TETHER: test the crash before it happens."

Say once on screen: **"All timings are QEMU/KVM numbers, not bare-metal QNX."**

### B11. MVP definition of done (must be true by the Dec 8 gate; moved from Dec 5, see `docs/decisions.md` SCHED-04)
- [ ] `wdt-i6300esb`: discovery, enable, unlock/preload/kick, all devctls, boot cause, slog2.
- [ ] `devp-ivshmem`: polling mode working at the target rate. Doorbell mode only if (c) passed.
- [ ] `flightctl` holds a stable closed loop from QNX.
- [ ] `kicker` uses health gating; HAM restarts on death and on missed heartbeat.
- [ ] Host: plant, bridge, QMP listener, ESC safe-state model, basic dashboard.
- [ ] **One scripted demo, reproducible 3 times in a row:** fly → crash (HAM) → hang (HAM) → stall (bite) → safe descent → reboot → "last reset: WATCHDOG" → resume.

---

# PART C: Additions (evidence, not features)

The budget is **≈10.5–12 hours** after the MVP. SOFIE is a gated stretch of 4–5 hours.

### C1. Day-1 design choices (≈1 h, built in from the start)
1. A **JSON Lines event log** with the fields `{t_mono_ns, src, event, fault_id, tier, ...}`. Guest events travel over `tether_evring`; the host writes them directly. `fault_id` is carried through injection → detection → reaction → recovery.
2. **`trace_logf()` markers** at the same points.
3. A **versioned bridge ABI** (B6) with a Python mirror.
4. **The kicker is a separate process** from day 1.
5. A **fault-injection command channel** (QNX message passing) and a **host orchestrator** that survives guest resets.
6. **YAML config with a seed.** QEMU, MuJoCo and SDP versions are written into every results JSON.
7. **Predictor inputs logged per 10 ms window**, so the campaign produces SOFIE training data for free:
   - runtime overrun ratio
   - sporadic budget exhaustions and replenishments
   - bridge round-trip time
   - polling or doorbell jitter
   - SEU count
8. **`docs/decisions.md`**: every hardware or API assumption with its source.
9. **Timer resolution check:** VERIFY QNX 8.0's clock period and timer options before trusting a 1 kHz loop. Record the result and any `ClockPeriod()` setting.

### C2. Fault-injection campaign (3 h · Dec 6–9)
- 1,000 injections across 4 classes, for example 900 process-level and 100 watchdog-level (VM resets take seconds each).
- Run unattended from the **host**.
- **Endpoints:**
  - detection time = injection → first detection event
  - recovery time = injection → first valid actuator command after restart
  - "contained" = the host ESC never received an unsafe command and reached safe state within budget
- **Report:** median, p99 and max **per tier**, plus the containment count. With zero failures, the rule of three bounds the failure rate at **3/N** (95% confidence).
- **Done when:** `results/campaign-*.json` and plots are committed, and the README section is written.

### C3. `tether-latency` (1 h · Dec 6)
- A cyclictest-style test: `clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME)` at 1 kHz, building a histogram of wake-up error.
- **Conditions:** idle, host stress (`stress-ng`), guest stress, and with/without vCPU pinning.
- **Report:** min, average, p99, p99.9 and max.
- **Label:** "QNX 8.0 guest on KVM, i7-14650HX: virtualisation-dominated; comparisons only."

### C4. Safety one-pager: `docs/safety.md` (2 h · Dec 9–10)
- A 10-row FMEA-lite table: failure mode → effect → detection → reaction → safe state → test ID.
- An ~8-node safety argument diagram (Mermaid).
- **Time budget:** fault detection time + fault reaction time < fault-tolerant time interval (FTTI), filled with **measured** p99 and max.
  - Derive the FTTI in MuJoCo: cut the motors at hover and measure the time until tilt exceeds X° (≈20 minutes of work).
- Use the vocabulary precisely: *independent monitoring*, *safe state*, *freedom from interference*.
- Add the line: **"Not a certified safety case; QEMU timing ≠ silicon."**

### C5. Judge mode (1 h · Dec 10)
`./tether judge` does the following:
1. Checks prerequisites (KVM, QEMU version, Python packages, the SDP environment).
2. Builds the image.
3. Boots it with the exact device flags.
4. Runs a 60-second scripted scenario.
5. Writes a results JSON and PNG plots.

Versions are pinned in `VERSIONS.md`. **Done when** it works from a clean checkout.

### C6. README pack (1.5 h · Dec 11–12)
README order:
1. One-liner and GIF
2. **For-judges table** (criterion → where to look)
3. Quickstart / judge mode
4. Architecture diagram
5. Driver APIs
6. Results (with the VM caveat)
7. Safety one-pager
8. **QNX technologies table** (mechanism → file:function → test → trace)
9. Codelab link
10. Limitations: VM numbers, missing stage-1 interrupt in QEMU, not certified
11. Prior art and credits: Linux i6300esb driver, QEMU ivshmem spec, Kiszka's patches
12. Licence

Add a one-paragraph shift-left framing in Impact.

### C7. Codelab and PR to the official catalog (1 h · Dec 11–13)
- **Title:** about the watchdog, built on the ENV-06 finding; working title "Why your QNX watchdog never fires" (`docs/decisions.md` CODELAB-01).
- **Format:** the qnx/codelabs `markdown/markdown-template.md` metadata format. Write the draft **while building** the watchdog driver (Dec 3–4, SCHED-04).
- **Sections:**
  1. Prerequisites
  2. Boot QNX in QEMU with an i6300esb
  3. Find the device through the PCI server
  4. Map registers
  5. Unlock, preload and kick
  6. Wrap it as a resource manager with devctls
  7. Drop privileges and log with slog2
  8. Watch it bite and read the boot cause
  9. Health-gated kicking (stretch)
  10. Troubleshooting
- **Process:** open a short proposal issue on github.com/qnx/codelabs, then the PR. Put the URL in the Devpost codelab field. Expect "under review" status at judging time.

### C8. Boot cause and least privilege (≤1.5 h · Dec 8–10)
- **Boot cause:** the driver reads the 0x1200 flag; the dashboard shows "last reset: WATCHDOG".
- **Least privilege:**
  - only the kicker's user can open `/dev/wdt0` (device permissions plus the iofunc access check);
  - `flightctl` runs as a non-root user and drops abilities after init with `procmgr_ability()` (VERIFY the ability names);
  - **a test shows the controller getting `EPERM`.**

### C9. SOFIE deadline-miss predictor (approved gated stretch: "AI warns, hardware decides")
- **Pre-check (optional, ≤45 min, any evening after Nov 28; compile only):**
  1. Use Maher's ROOT master dev build to generate a dummy 8→16→1 MLP header.
  2. `grep` for `SOFIE_common.hxx`; it must be **absent**.
  3. Compile it with `qcc` for x86_64 QNX against a hand-written column-major `extern "C" sgemm_`.
- **Go/no-go on Dec 8:** build it only if the full demo works end to end. Time-box it to 4–5 h.
- **Build:**
  - `Options::kNoWeightFile` (weights embedded in the header).
  - Construct the Session **once**, before the real-time loop, and call `doInfer()` with caller-owned buffers, so nothing is allocated per cycle.
  - Train on the campaign logs (C1 item 7) on the host: PyTorch → ONNX → SOFIE.
  - Label = "deadline miss within the next K cycles".
- **Report:** precision, recall, median warning time over the watchdog on a held-out campaign, and inference time from a per-thread CPU clock.
- **It is advisory only:** it shows on the dashboard and **never actuates**.
- **Kill it** if the header doesn't build on QNX within 2 h or if AUC < 0.7. Drop it silently.

### C10. Leftover polish (only if time remains)
- `make ARCH=aarch64le` cross-build target (compile only; runtime tested on x86_64 q35 only).
- Host unit tests for the register sequences, against a fake MMIO backend.
- Host-only GitHub Actions (lint and Python tests), only if it takes ≤30 min.

### C11. Not adding (reasons in the report)
- aarch64 runtime bring-up
- QNX on AWS Graviton
- MuJoCo in the browser
- ROS 2 / Gazebo / Webots adapters
- QNX SDP in CI
- Docker / devcontainer
- a full secpol policy
- ISO 26262 / ASIL claims
- an arXiv paper
- any AI that actuates
- extra devices
- a Community Choice campaign beyond one post
- publishing the private CRaTER method

---

# PART D: Timeline A to Z

| Date | Goal | Tasks | Exit check |
|---|---|---|---|
| **Nov 23–25** | Environment | Ubuntu 24.04 under WSL2 with nested KVM (decided 2026-11-24, `docs/decisions.md` ENV-02; label timings "QEMU/KVM nested in WSL2"); QNX SDP 8.0; `mkqnximage` headless x86_64 image; `scripts/run-qemu.sh` with i6300esb + ivshmem-plain + QMP; `tools/probe/pci-probe.c`; repo skeleton, LICENSE, `.gitignore`; read the installed QEMU's model sources → `decisions.md` | `pci-tool`/the probe lists 8086:25ab and 1af4:1110; the guest reads bytes the host wrote to `/dev/shm/tether` |
| **Nov 28: KILL TEST** | Feasibility | **(a)** enable i6300esb and don't kick → QMP `WATCHDOG` + VM reset → 0x0c reads 0x1200 after reboot. **(b)** 1 kHz host↔guest exchange through BAR2 by polling. **(c)** *optional:* ivshmem-doorbell MSI-X → pulse | Write `docs/gates/2026-11-28.md`. **(a) or (b) fails → NO-GO → RadGuard-RT fallback** (Maher decides). (c) fails → GO with polling |
| Nov 28–29 | Watchdog driver | `wdt-i6300esb` resmgr, devctls, boot cause, tests; **codelab draft in parallel** | Tests pass on QEMU |
| Nov 29–30 | Bridge driver | `devp-ivshmem` resmgr, ABI header, host bridge, event ring, time sync; doorbell mode only if (c) passed | 500 Hz exchange (GATE-01) plus jitter histogram |
| Dec 1–3 | Plant and controller | MuJoCo plant, `flightctl` (`SCHED_SPORADIC`), basic dashboard | Stable closed loop. **Dec 2 check:** if hover is unstable, switch to an ROV depth-hold plant |
| Dec 6–8 | Safety layers | Kicker health gating, HAM config, `seu-inject`, fault channel, QMP listener + ESC safe state | **GATE Dec 8** (moved from Dec 5, `docs/decisions.md` SCHED-04, which has the dated work order): the full scripted demo passes 3× in a row → `docs/gates/2026-12-08.md` |
| Dec 6–9 | Evidence | `tether-latency` (Dec 6); campaign runner + overnight runs (Dec 7–9); boot cause + least privilege (Dec 8–9) | Results committed |
| **Dec 8** | SOFIE gate | If the end-to-end gate passed (same day) and things are on schedule → SOFIE build (4–5 h, by Dec 12) | `docs/gates/2026-12-08.md` |
| Dec 9–10 | Safety and judge mode | `docs/safety.md` with derived FTTI and measured numbers; `./tether judge` | Judge mode works from a clean clone |
| Dec 10–11 | Video | Record the storyboard (B10); edit to ≤2:55 | Upload as unlisted |
| Dec 11–12 | Docs | README pack (C6); codelab final (proposal issue + PR to qnx/codelabs opened Dec 10, REPO-01) | **Devpost draft saved Dec 12** |
| Dec 13 | Buffer | Fix anything broken; proofread; check links | — |
| **Dec 14** | **Submit** | Final Devpost submission; video public (repo public since Dec 10, REPO-01) | Submitted |

**If the Dec 8 gate fails** (it may slip to Dec 10 at the latest; `docs/decisions.md` SCHED-07): cut to a 200-fault campaign + judge mode + README + video + Devpost submission + codelab PR. Drop the safety page polish, SOFIE and leftovers.
**Time-box rule:** a task more than 50% over its estimate → stop and report options to Maher.

---

# PART E: Risks and mitigations
| Risk | Likelihood | Mitigation | When checked |
|---|---|---|---|
| Time overrun (MVP ≈90 of 80–110 h) | High | Gates, the cut list, the not-adding list | Dec 8 |
| Scope creep | High | Part G rule 2; `docs/future-work.md` | Every session |
| Doorbell MSI-X fails in the QNX 8.0 guest | Medium | Polling mode (same demo) | Nov 28 |
| Quadrotor hover unstable | Medium | ROV depth-hold plant | Dec 2 |
| KVM or timing issues under WSL2 | Medium | Ubuntu on an external USB SSD, or a same-disk dual boot (after a backup, BitLocker key saved) | Nov 23 |
| Timer resolution too coarse for 1 kHz | Medium | `ClockPeriod`/timer options; or run a 500 Hz loop and say so. **Happened:** 500 Hz with a data-driven loop (GATE-01) | Nov 24–25 |
| "Why a driver for an emulated chip?" | Medium | Test-rig framing + B3 facts | Write-up |
| A rival ships an ivshmem bridge | Medium | Push the public repo early; weekly GitHub check | Weekly |
| Devices not enumerated, or image can't take devices | Low–medium | Raw `qemu-system-x86_64` command line; fallback RadGuard-RT | Nov 28 |
| Installed QEMU differs from master | Low | Read the installed version's source | Nov 24 |
| "Not built with the DDK" | Low | Write-up names the QNX driver frameworks used | Write-up |
| Screen issue on hosts with more than 32 GB of RAM | Low | Headless image | Nov 23 |

---

# PART F: Submission pack

### F1. Devpost write-up (map each section to a criterion)
- **Inspiration:** the ROV/drone runaway problem; HIL rigs are expensive; safety paths are untestable before hardware exists. *(Impact)*
- **What it does:** the tiers, the drivers, the demo. *(Design)*
- **How we built it:** the two drivers, PCI server, resource managers, pulses, HAM, sporadic scheduling, tracelogger. *(Tech + QNX-specific bonus)*
- **Results:** campaign numbers, latency (VM caveat), the safety time budget. *(Tech)*
- **Challenges:** QEMU's missing stage-1 interrupt, MSI-X, timer resolution, honest VM measurement. *(Innovation: understanding of the problem space)*
- **What's next:** aarch64 `virt`, real-silicon validation, more plants. *(Impact)*
- **Built with:** QNX SDP 8.0, QEMU/KVM, MuJoCo, Python, C.

### F2. Final checklist
- [ ] Repo is public, with LICENSE detected, README complete and judge mode working.
- [ ] Video is ≤2:55, public or unlisted, and the link works.
- [ ] Category is **Low-level Software**; codelab URL is in its field.
- [ ] No licence, SDP files or secrets in the repo; no private research method.
- [ ] Every timing number is labelled as VM.
- [ ] Submitted **Dec 14**.

---

# PART G: Rules for Claude Code
1. **Start of every session:** read `CLAUDE.md`, this plan's Parts D and G, `docs/decisions.md` and the latest `results/`. Then state the current milestone, its exit check and a ≤5-step plan **before** writing code.
2. **No scope creep.** Anything not in Parts B–D goes into `docs/future-work.md`. Ask Maher before doing it.
3. **Hardware truth comes from QEMU source and QNX docs.** Cite file and line or the doc in `docs/decisions.md`. Never invent register semantics or API names; mark unknowns **VERIFY**.
4. **Small verified steps:** build → run on QEMU → paste **real** output → commit. Never claim something works without running it.
5. **Secrets and licences:** never commit the QNX licence, SDP files, keys or tokens. Keep `.gitignore` current.
6. **Privacy:** only public CRaTER rates and a standard threshold detector. No private research method.
7. **Honest numbers:** every timing is labelled "QEMU/KVM". No absolute "µs-precise QNX" claims.
8. **Code standards:**
   - C with `qcc` for QNX code; `-Wall -Wextra -Werror` where practical
   - check every return value
   - **no heap allocation inside the real-time loop**
   - slog2 for drivers
   - follow QNX resource-manager patterns from the docs
   - Python ≥3.10 for host code, with type hints
9. **Tests:**
   - host unit tests for register sequences (fake MMIO)
   - scripted QEMU tests for the drivers
   - the demo script is the integration test
10. **Commits:** small and descriptive. Push the public repo **early** (to establish priority) with an Apache-2.0 LICENSE.
11. **Gates:**
    - Stop at Nov 28 and Dec 8 (end-to-end gate and SOFIE gate, SCHED-04).
    - Write `docs/gates/<date>.md` with commands, outputs and a verdict.
    - **Never continue past a failed gate without Maher's decision.**
12. **Ask before:**
    - installing system packages not in this plan
    - adding dependencies
    - changing the architecture or the ABI
    - touching anything outside the repo
13. **Time boxes:** at 150% of an estimate, stop and report options.
14. **Documentation as you go:**
    - `decisions.md` updated in the same commit as the code it explains
    - the codelab drafted during Nov 28–29
    - `results/` committed with versions
15. **End of session:** report what was done, real outputs, what's next and any blockers, in ≤10 bullets.

---

# PART H: Prompts

### H1. Kickoff prompt (paste into Claude Code first)
```
You are my engineering partner for TETHER, my QNX Global Hackathon 2026 entry (submission Dec 14).
Read CLAUDE.md and docs/TETHER_PLAN.md completely before doing anything.

1. Summarise back to me, in at most 10 bullets: the project, the Nov 28 kill test, and the rules in Part G.
2. Check my machine and report: OS, /dev/kvm, QEMU version, Python version, whether QNX SDP 8.0 is installed
   (~/qnx800) and whether qnxsdp-env.sh sources cleanly. Do not install anything yet; list what is missing.
3. For the installed QEMU version, confirm the i6300esb and ivshmem behaviour described in Part B
   (stage-1 interrupt, stage-2 action + QMP WATCHDOG event, reboot flag 0x1200, doorbell = MSI-X only).
   Record the findings with file:line in docs/decisions.md.
4. Create the repo skeleton from CLAUDE.md §4 with stub files only, plus LICENSE (Apache-2.0),
   .gitignore (QNX licence, SDP, build outputs, results/raw) and VERSIONS.md.
5. Write scripts/build-image.sh (mkqnximage, headless, x86_64) and scripts/run-qemu.sh
   (KVM, q35, -device i6300esb -watchdog-action reset, ivshmem-plain backed by /dev/shm/tether,
   QMP on /tmp/tether-qmp.sock).
6. Write tools/probe/pci-probe.c: find 8086:25ab and 1af4:1110 through the PCI server and print BARs and IRQ info.

Stop after step 6. Report what works, the exact outputs and any blockers. Do not start the drivers yet.
```

### H2. Per-session prompt
```
Continue TETHER. Today is <DATE>. Milestone: <copy the Part D row>. Exit check: <copy>.
Read CLAUDE.md, Parts D and G of docs/TETHER_PLAN.md, docs/decisions.md and the latest results first.
Give me a plan of at most 5 steps, then execute step by step on QEMU with real outputs.
Stop when the exit check passes or a step exceeds its time box by 50%, then report in at most 10 bullets.
```

### H3. Gate prompts
```
NOV 26 KILL TEST: Run the kill test exactly as Part D defines: (a) un-kicked i6300esb -> QMP WATCHDOG + reset
-> 0x0c reads 0x1200 after reboot; (b) 1 kHz host<->guest exchange via BAR2 polling; (c) optional MSI-X doorbell -> pulse.
Write docs/gates/2026-11-28.md with commands, outputs and verdict GO / GO-with-polling / NO-GO. Stop there.
```
```
DEC 8 GATE (moved from Dec 5, SCHED-04): Run the full scripted demo (fly -> crash -> hang -> stall -> bite -> safe descent -> reboot -> resume)
three times in a row. Write docs/gates/2026-12-08.md with outputs and verdict. If it fails, propose the
Part D cut list and wait for my decision.
```
```
DEC 8 SOFIE GATE: Confirm the end-to-end gate passed and the schedule holds. If yes, follow Part C9 exactly
(time box 4-5 h, kill rules). If no, record "SOFIE skipped" in docs/gates/2026-12-08.md and continue Part D.
```

### H4. Final-week prompts
```
README: Rewrite README.md in the Part C6 order. Build the For-judges table and the QNX technologies table from the
real code (file:function) and real results. Keep every timing labelled as QEMU/KVM.
```
```
DEVPOST: Draft the Devpost write-up from Part F1 using only real results from results/. At most 600 words.
```
```
CODELAB: Finalise codelab/ in the qnx/codelabs markdown template, dry-run it on a clean QEMU image,
then prepare the proposal issue text and the PR description for github.com/qnx/codelabs.
```

---

# Appendix 1: Command cheat sheet (VERIFY on the installed versions)
```bash
# Append to the run command that mkqnximage generates:
-enable-kvm -machine q35 -cpu host -smp 2
-device i6300esb -watchdog-action reset            # or: -action watchdog=reset
-qmp unix:/tmp/tether-qmp.sock,server=on,wait=off

# Polling mode (MVP):
-object memory-backend-file,id=hm,share=on,mem-path=/dev/shm/tether,size=4M
-device ivshmem-plain,memdev=hm

# Doorbell mode (only if MSI-X works in the guest):
ivshmem-server -F -S /tmp/tether.sock -M tether -l 4M -n 1      # host, foreground
-chardev socket,path=/tmp/tether.sock,id=ivsh -device ivshmem-doorbell,chardev=ivsh,vectors=1

# Watch QMP events (WATCHDOG arrives as {"event":"WATCHDOG","data":{"action":"reset"},...}):
socat - UNIX-CONNECT:/tmp/tether-qmp.sock     # then send {"execute":"qmp_capabilities"}
```

# Appendix 2: Sources
- Hackathon: https://qnx.devpost.com/ · rules: https://qnx.devpost.com/rules
- QEMU i6300esb model: https://github.com/qemu/qemu/blob/master/hw/watchdog/wdt_i6300esb.c
- QEMU ivshmem spec: https://www.qemu.org/docs/master/specs/ivshmem-spec.html
- Linux i6300esb driver (reference): https://github.com/torvalds/linux/blob/master/drivers/watchdog/i6300esb.c
- Kiszka's U-Boot series: https://ratatoskr.run/u-boot/2026/09/17514137/t · Linux patch: https://ratatoskr.run/linux-watchdog/2026/09/17537519/t
- QNX HAM: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.prog/topic/process_High_Availability.html
- QNX InterruptAttachEvent: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/interruptattachevent.html
- QNX PCI server MSI: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/module_msi.html
- mkqnximage: https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkqnximage.html
- QNX codelabs repo: https://github.com/qnx/codelabs
- SOFIE helpers (ROOT master): https://root.cern/doc/master/SOFIE__common__helpers_8cxx_source.html
