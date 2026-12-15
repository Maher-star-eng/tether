# Decisions and verified facts

Every hardware or API assumption goes here with its source (plan Part G rule 3).
Status values: **VERIFIED** (read in source or measured), **VERIFY** (not yet checked; do not build on it), **DECISION** (a choice, with the reason).

QEMU sources were read from <https://gitlab.com/qemu-project/qemu> on 2026-11-23:

| Ref | Commit or tag | Watchdog model file | ivshmem file |
|---|---|---|---|
| master | `2bfbe39d0fff8af881cffe2bab9b615e77807c35` | `hw/watchdog/wdt_i6300esb.c` | `hw/misc/ivshmem-pci.c` |
| latest release | `v11.1.3` | same | same |
| Ubuntu 24.04's QEMU | `v8.2.2` | same | `hw/misc/ivshmem.c` (older name) |

Line numbers below refer to **master** unless stated. The installed QEMU is Ubuntu 24.04's 8.2.2 (ENV-02), the third row of the table. What was re-checked against it is in VERIFY-QEMU-INSTALLED.

---

## SCHED: schedule changes

**SCHED-01 (2026-11-24, decided by Maher).** Ubuntu goes on a second SSD instead of a partition of the Windows disk, so the environment milestone extends to Nov 25 and the kill test moves from Nov 25 to Nov 26. CLAUDE.md section 6 and plan Part D were updated to match. Later milestones keep their dates: work planned for Nov 26–30 was partly done early (watchdog register layer with tests, bridge ABI with its Python mirror, QMP listener, kill-test tools), which absorbs the day. The Dec 5 gate is unchanged.

**SCHED-02 (2026-11-27, decided by Maher).** The kill test moves from Nov 26 to **Nov 28**. It did not run on Nov 26 because the QNX SDP 8.0 was not installed yet (myQNX licence step); this is a slip, not a failed gate. The QNX-free half of the environment was already done on Nov 24 (ENV-02: KVM in WSL2, QEMU 8.2.2 with both devices in `query-pci`, host tests pass). To keep Dec 1 onward and the Dec 5 gate unchanged, the two driver milestones behind it compress into Nov 28–30: `wdt-i6300esb` Nov 28–29 (its register layer is already done and tested), `devp-ivshmem` Nov 29–30 (the bridge ABI, host bridge loop and dashboard are already done). The gate runbook is renamed `docs/gates/2026-11-28.md`. Past reports keep their original dates.

**SCHED-03 (2026-12-02, decided by Maher; relayed by the "Tether plan review" session).** The kill-test gate closes on **Dec 2**, not Nov 28. Nov 28 passed before it could run: the SDP arrived on Dec 1 and the HAM add-on on Dec 2 (ENV-04). Test (a) ran and passed on Dec 2 (ENV-06), (b) runs the same day, and **(c) is skipped** (ENV-03: `ivshmem-server` is not in Ubuntu's QEMU packages; and the plan's rule is to keep polling and not fight it). If (b) passes the verdict is **GO with polling**. (Outcome, same day: (b) failed, so the gate table gives **NO-GO**, which is Maher's to decide; see the gate file.) This entry changes no later date: the Dec 5 gate and the Dec 3–5 work are not touched here. The runbook keeps its file name `docs/gates/2026-11-28.md`.

**SCHED-04 (2026-12-03, decided by Maher).** The end-to-end gate moves from **Dec 5 to Dec 8**: the full scripted demo on QNX, three clean runs in a row, recorded in `docs/gates/2026-12-08.md` (the same file holds the SOFIE go/no-go, PRED-01). Reason: QNX arrived on Dec 1–2 (ENV-04), so the driver and controller milestones of Nov 28 – Dec 3 could not run on time. Nothing else in the plan changes: all additions and all later milestones stay, except that the repo goes public and the codelab PR opens on Dec 10 (REPO-01). Work order and dates up to the gate:

| Date | Work | Exit check |
|---|---|---|
| Dec 3 | Kill test (b) rerun at 500 Hz (GATE-01). `wdt-i6300esb` starts at once, using the proven ECAM recipe (ENV-06) | (b) verdict in `docs/gates/2026-11-28.md` |
| Dec 3–4 | `wdt-i6300esb` resmgr: PCI discovery, ECAM config enable, unlock/kick/preload, devctls SET_TIMEOUT, KICK, GET_STATUS, GET_BOOT_CAUSE, slog2; codelab notes while building | `/dev/wdt0` tests pass on QEMU |
| Dec 4–5 | `devp-ivshmem` (polling): BAR0 + BAR2, `/dev/tether0`, WAIT_FRAME, RING, STATS; host bridge against the real guest | Exchange at the rate GATE-01 settles, with a latency histogram |
| Dec 5–6 | `flightctl` on QNX (`SCHED_SPORADIC`), closed loop with the MuJoCo plant | Stable hover driven from QNX |
| Dec 6–7 | `kicker` (kicks only while the controller is healthy) + HAM config + fault channel | crash → HAM restart; stall → bite → safe descent |
| Dec 7–8 | Full scripted demo: fly → crash → hang → stall → bite → safe descent → reboot → "last reset: WATCHDOG" → resume | **GATE Dec 8:** 3 clean runs in a row |
| Dec 8 | SOFIE go/no-go, rule unchanged (PRED-01) | Same gate file |

After the gate, the plan's dates stand: evidence Dec 6–9 (work that does not need the full demo may start earlier), safety page and judge mode Dec 9–10, repo public and codelab PR Dec 10, video Dec 10–11, README and Devpost draft (saved Dec 12) Dec 11–12, buffer Dec 13, **submit Dec 14**. The hard deadline is Dec 15, 2:00 pm ET (9:00 pm Cairo). **If the Dec 8 gate fails,** the existing cut rule applies: the 200-fault campaign, judge mode and the README; everything else is dropped. CLAUDE.md section 6 and plan Part D now name Dec 8 for the gate and point here for the dated order.

**GATE-01 (2026-12-03, decided by Maher): the kill-test (b) NO-GO is answered with a 500 Hz rerun.** Rerun (b) at 500 Hz at SCHED_FIFO priority 50, with limits fixed before the run: at most 1% of host frames missed, at least 495 answers per second, round-trip p99 under 10 ms, wake-up lateness p99 under 2 ms. Only the real-time run counts; the normal-priority run is recorded too. The guest logs (host frame − last seen frame) every cycle, so the phase-slip explanation of the 1 kHz failure is confirmed or rejected, not assumed (rule fixed before the run: CONFIRMED if at least 90% of skip cycles sit next to a repeat). If the rerun still fails: no clock tuning; the guest loop becomes data-driven, waiting for a new host frame before computing (like a flight controller waiting for IMU data-ready). **The simulator never steps on guest commands:** during a guest stall the physics keeps running, so the drone visibly falls. Runs and verdict: `docs/gates/2026-11-28.md`, `results/killtest-b-500hz.json`, `results/killtest-b-500hz-data.json`.

**GATE-01 outcome (2026-12-03, checked by Claude against both results files): GO with polling, at 500 Hz with a data-driven guest loop.** All timings are QEMU/KVM nested in WSL2, one run each.
- **The plain 500 Hz gate run failed:** 8.56 % missed, 462.1 answers/s; the round trip and the wake-up lateness passed.
- **Phase slip CONFIRMED** on the 1 kHz diagnostic run: 92.9 % of skip cycles sit next to a repeat (rule ≥ 90 %, fixed before the run).
- **The data-driven variant passed all four limits** at SCHED_FIFO 50. Its definitions were committed in `8c11ef2`, before it ran.
  - The design: the host writes frames every 2 ms; the guest checks `host_seq` at every 1 ms tick and computes only on a new frame.
  - The result: 0.013 % missed, 498.8 answers/s, round trip p99 2.14 ms, wake-up lateness p99 ≤ 0.42 ms.
- **Caveats:**
  - one 10 ms guest stall (4 frames) that the tool's deadline counter did not flag;
  - the margin is 498.8 against 495, in one run;
  - the guest clock ran 0.2–2.4 % fast against the host's, cause unknown;
  - not covered: 1 kHz, longer runs, run-to-run spread.
- **Design consequences:**
  - the QNX control loop is **500 Hz**;
  - `devp-ivshmem` polls `host_seq` at the 1 ms tick, and `TETHER_WAIT_FRAME` returns only on a new frame;
  - for QNX runs the host bridge publishes frames at 500 Hz, the physics keeps its own step, and the host never waits for the guest;
  - `flightctl` and the kicker measure the time since the last new frame or answer themselves, rather than trusting a counter.

**PRED-01 (2026-12-03, decided by Maher): the SOFIE/TMVA deadline-miss predictor stays.** Its original rule stands (CLAUDE.md section 8): go/no-go on Dec 8; cut if AUC < 0.7 or if the header does not build on QNX within 2 h. It is advisory only, never actuates, and must never block the main demo path.

**CODELAB-01 (2026-12-03, decided by Maher): ENV-06 is the codelab's hook.** The title is about the watchdog, not "your first PCI driver"; working title "Why your QNX watchdog never fires". Before the write-up: pin down the exact SDP 8.0.6 call that issued the 32-bit config write (function name, header, library), and check whether a correct-width config-write API exists (assigned to the WSL2 session after GATE-01; result in `results/env06-cfg-width.json`). Required wording: "QEMU's i6300esb model only accepts exact-width config writes; this path widened them." It is never called a QNX PCI server bug.

**REPO-01 (2026-12-03, decided by Maher): the repo stays private until Dec 10.** Before it goes public: (1) `git filter-repo` removes `docs/TETHER_PLAN.md` and every progress report (`docs/reports/`) from the whole history, while the commit history itself stays, because it shows the work was done during the hackathon; (2) the personal detail once in ENV-02 is removed from the whole history too, since a new commit alone does not remove it (the current text was reworded on Dec 3); (3) CLAUDE.md is audited for odds and rival names. On Dec 10 the repo goes public and the qnx/codelabs PR opens. The history rewrite needs a force-push, so Maher confirms it on the day.
- **Update (2026-12-03, decided by Maher after progress report 4):** the clean-up with force-push is approved in principle for Dec 10; Maher is still asked on the day. Before it runs, a `git bundle create <file> --all` backup is written outside the repo and verified: a clone from the bundle must list the same branches and the same `main` commit as the repo.

**PRESENT-01 (2026-12-03, decided by Maher): presentation rules, no new scope.**
- The video and the README lead with tier 3: watchdog bite → QMP event → ESC safe state → descent → VM reset → "last reset: WATCHDOG" → flight resumes. Tiers 1 and 2 come after.
- The README has a table of claim → evidence file → how to reproduce, plus a "What is verified / what is not" section.
- The 15 deliberate breakages that the tests caught are called "negative controls".
- A "Drivers" section gives the PCI IDs, the resource-manager paths, and the exact SDP headers, libraries and PCI-server APIs used.
- A QNX-technologies table lists security policies honestly as "not used".
- Every timing is labelled "QEMU/KVM nested in WSL2".
- Judge mode gets a host-only replay path for judges who don't have QNX installed.
- Devpost title: "TETHER: hardware-watchdog fault recovery for a QNX flight controller", with the line "Not related to himanshu748/tether-qnx."

**SCHED-05 (2026-12-03, decided by Maher after progress report 4): GO for the flight controller on QNX.** Order:
1. Two host pieces: the host bridge publishes frames at 500 Hz while the physics keeps its own step (GATE-01); a host reader moves the guest event ring (BRIDGE-04) into the JSONL log and the dashboard.
2. `flightctl` on QNX.
3. `kicker` + HAM.
4. The full scripted demo for the Dec 8 gate (SCHED-04).

The codelab draft is written in parallel by the manager session (CODELAB-02).

**TEST-01 (2026-12-03, decided by Maher): test output is never filtered again, and every run keeps its full log.** Reason: in the host-test run for progress report 4, `host/sim` failed once and the cause was lost, because that run's output had been piped through `grep`.
- `scripts/test-host.sh` writes its full output to `logs/test-host/<UTC time>.log` and runs the Python tests verbose, so the log names every test.
- `scripts/loop-tests.sh -n N DIR` runs one test directory N times and keeps every run's log under `logs/loop/` (local and gitignored, like `results/raw/`).
- The `host/sim` failure is looped (50 runs first) until it reproduces, then fixed. **It must be closed before the Dec 8 gate.**
  - First loop (2026-12-04, 50 runs of `host/sim`): 49 passed. Run 38 failed in `test_12_smoke_dashboard_subprocess` (the dashboard never showed GUEST mode within the test's 6 s). It happened in the same second that Gemini was rewriting `host/bridge/abi.py`, which the dashboard loads, so it doesn't count as a clean repeat. The test now reports what the dashboard showed when it fails, and it is being looped on its own under load.
  - Second loop (2026-12-04, with the new diagnostics, no files being edited): `test_12` alone **100 of 100** passed, while the whole `host/sim` directory ran alongside as load, **25 of 25** passed. The one failure's saved log fits a simulator subprocess that never came up (the dashboard saw no mode at all, not a wrong one), which is what a module being rewritten during its import produces.
  - **Closed (Claude, 2026-12-04):** not reproduced in 125 runs; most likely cause, a source file edited during the run. The diagnostics stay in the test, so a repeat in the gate runs would show its cause. Rule kept from now on: no test loop runs while an agent is editing files the tests load.
- Found while setting this up: on the Windows box `python3` is the Microsoft Store stub and the default `python` has no MuJoCo, so the MuJoCo tests would skip and still pass. Both scripts now prefer the repo's `.venv` when it exists.

**CLOCK-01 (2026-12-03, decided by Maher): one clock per number.**
- Any timing that crosses from QNX to the host is measured on the host clock only, or converted to it through the `tether_sync` records. This covers fault → detection → bite → safe state → resume, and FDTI/FRTI/FTTI. (`sync.guest_mono_ns` is written by the guest at every 1 ms tick; the host pairs it with its own time when it reads it.)
- Guest and host clocks are never mixed in one number.
- Guest-only timings stay on the guest clock and are labelled so: loop period, CPU budget, kick spacing, wake-up lateness.
- Every timing in a results JSON names its clock: `host`, `guest`, or `guest->host via sync`.
- The host's event-ring reader stamps each guest record with the host time at which it read it (`t_mono_ns`, host clock). It keeps the guest's own stamp in a separate field (`t_guest_ns`) and never puts a guest time in `t_mono_ns`.
- Reason: the guest clock ran 0.2–2.4 % fast against the host's (GATE-01), so a mixed number carries an unknown error.

**THRESH-01 (2026-12-03; rule decided by Maher, values chosen by Claude): the kicker's and HAM's thresholds tolerate VM pauses.**
- **Measured so far (QEMU/KVM nested in WSL2):**
  - a 10 ms guest stall in the GATE-01 run;
  - in the DEVP-01 60 s run at FIFO 50: longest gap between answers 4.7 ms (p99 3.1 ms), worst driver tick lateness 2.5 ms.
- **Rule:**
  - every threshold is at least 10× the worst pause seen;
  - where one pause can inflate a single sample, a time window is judged instead of the sample.

| Threshold | Value | Why |
|---|---|---|
| `flightctl` `TETHER_WAIT_FRAME` timeout | 20 ms (10 frames) | On a timeout `flightctl` is still alive: it beats and logs `data_stale`, but computes nothing. "No data from the host" must not look like "controller dead". |
| `flightctl` liveness beat to the kicker | every loop pass (new frame or timeout) | Same reason |
| Kicker: beat too old | 100 ms | 10× the 10 ms pause, 21× the 4.7 ms gap |
| Kicker: CPU budget blown | the control thread used more than 50 ms of CPU in the last 100 ms (50 %) | A VM pause while the thread runs is billed to it as CPU time, so a one-sample budget check would trip on a pause. One 10 ms pause adds 10 %; a runaway loop gives about 100 %. |
| Kick period | 50 ms | 20 kicks per watchdog timeout |
| Watchdog timeout, last kick to bite | 1 s | The value WDT-01's QEMU run used (bite at 993.9 ms) |
| HAM heartbeat | period 50 ms; restart after 4 missed (about 200 ms) | 20× the pause, and well before the bite |

- **Ordering check:**
  - A hung `flightctl`: the kicker stops kicking at 100 ms, so the bite would come at about 1.1 s. HAM restarts `flightctl` at about 200 ms plus the restart time, and kicks resume when its beats come back. So a hang is a tier-2 HAM restart, not a bite, with about 0.9 s minus the restart time to spare.
  - A whole-guest stall stops the kicker and HAM together, so the bite comes at most 1 s after the last kick (tier 3).
- **Rechecks:**
  - These values are checked against the longest pause in the unattended driver-suite runs (EVID-01) and in the gate runs. A pause longer than one fifth of a threshold raises that threshold before the gate.
  - The exact meaning of HAM's heartbeat parameters (period and missed counts in `ham_attach_self()` / `ham_condition()`) is checked in the QNX 8.0 HAM docs before the kicker spec, and recorded in QNX-DOC.
- **Rechecked (Claude, 2026-12-04): two values above no longer hold. Waiting for Maher's decision (THRESH-02).**
  - **HAM cannot beat every 50 ms.** `HAMHBEATMIN` in the SDP's `ha/ham.h` is 1,000,000,000 ns: HAM's shortest heartbeat interval is 1 s (QNX-DOC-06). With one missed beat allowed, HAM notices a hung `flightctl` 1–2 s after it hangs, not about 200 ms. So the ordering check above fails: the kicker stops kicking at 100 ms and the watchdog bites at about 1.1 s, before HAM can act. A hang would be a tier-3 bite, not a tier-2 restart.
  - **VM pauses are longer than assumed.** The unattended driver-suite batch (EVID-01, `results/devp-qemu-x20.json` notes) showed answer gaps of 86, 125, 126 and 129 ms (QEMU/KVM nested in WSL2). In the two worst runs the host publisher itself woke 125–126 ms late, so the whole WSL2 VM stalled, not only QNX; QNX's own 1 ms tick was at most 102 ms late (run 12). Both runs overlapped Windows idle-timeout standby periods in the Windows System log. 102 ms is more than one fifth of the 100 ms kicker threshold and of the 200 ms HAM threshold, so both must rise by the rule above. A host-only stall only makes `flightctl` see stale data, which is not a recovery trigger; a guest stall pauses the kicker and HAM too.
  - **A frozen command is not a safe state.** The host ESC keeps applying the last command while the guest is silent. A sim check (hover at 500 Hz, then the command frozen; not committed) shows that in still air the drone holds for 3 s, but after a 2 N side push it tilts 12° after 0.2 s, 53° after 0.5 s, 97° after 0.7 s and flips by 1.0 s. So the time from a hang to recovery matters for the flight, not just for the logs.

**EVID-01 (2026-12-03, decided by Maher): evidence, no new features.**
- (a) Each driver's 11-step QNX suite (`tools/wdtctl/run_wdt_qemu.py`, `tools/tetherctl/run_devp_qemu.py`) runs about 20 times unattended, overnight. The result is reported as "N of N runs", and every run's JSON is kept.
- (b) After the Dec 8 gate passes: 30 minutes of fault-free flight on QNX, counting false recoveries (HAM restarts, withheld kicks, bites, ESC safe-state entries), with a target of 0. The README calls it "negative control for the recovery system".

**CODELAB-02 (2026-12-03, decided by Maher): the codelab draft starts now,** written by the manager session in parallel with `flightctl`. Hook: ENV-06. It explains why bypassing the PCI server for 0x60/0x68 is safe: only those two vendor-specific registers, written once at init, before the driver drops privileges. Wording rule unchanged (CODELAB-01).
- **Checked against the driver (Claude, 2026-12-04): not true yet.** `wdt-i6300esb` maps the device's ECAM page once at start-up. But:
  - it writes CONFIG (0x60) and LOCK (0x68) whenever `WDT_SET_TIMEOUT`, `WDT_ENABLE` or `WDT_DISABLE` is called, not only at init;
  - its ECAM write helpers accept any offset in the 4 KB page, not just 0x60 and 0x68;
  - it keeps the I/O privilege it took at start-up (`ThreadCtl(_NTO_TCTL_IO)`) and drops nothing.
  
  Until Maher decides between changing the driver and changing the sentence, the draft describes the driver as it is and marks the gap.

**HANG-01 (2026-12-06, decided by Maher after progress report 5): a hung `flightctl` is caught by the kicker (option A), and HAM restarts it.** This answers the THRESH-01 recheck (HAM's 1 s minimum heartbeat, QNX-DOC-06).
- **Detection and reaction:**
  - the kicker sees the controller's beats stop (or its budget blown), kills `flightctl`, and HAM's death condition restarts it in ms;
  - **(b) at the same moment** the kicker raises `safe_state_req` through `/dev/tether0`, so the host ESC starts the safe descent during the restart gap instead of holding a frozen command (THRESH-01: a frozen command flips a pushed drone within about 1 s).
- **(a) No false escalation:** after the kill, the kicker **keeps kicking** for a bounded grace window. It stops kicking only if the controller has not come back by the end of the window, and then the bite is tier 3. The window = measured restart p99 + the 129 ms VM-pause margin (EVID-01); the value goes into THRESH-02.
- **(c) Hand-back rule:** defined in THRESH-02 below.
- **(d) HAM's 1 s heartbeat stays** as a backstop for a controller that is alive but whose kicker path failed. `HAMHBEATMIN` (1 s, SDP `ha/ham.h`) is a documented QNX constraint and goes into the README's "What we learned".
- **(e) Campaign metric:** the number of tier-2 faults that escalated to a watchdog bite, target 0, reported next to the per-tier times (C2).

**THRESH-02 (2026-12-06; rules decided by Maher in HANG-01, values to be measured; Claude).** Replaces the HAM rows of THRESH-01. Every value below is provisional until the run that measures it, and is then written here with its source.

| Threshold | Value | Source / status |
|---|---|---|
| Kicker: beat too old → hang | 300 ms (provisional) | 2.3× the 129 ms worst VM pause (EVID-01). The 10× rule of THRESH-01 can't hold here: 10× would be 1.3 s, longer than the watchdog. A pause longer than this is a real false recovery and is counted (EVID-01 (b)) |
| Kicker: CPU budget blown | > 500 ms of CPU in the last 1 s window (50 %) | THRESH-01 rule, window raised so a 129 ms pause adds at most 13 % |
| Kicker: grace window after a kill | **286 ms** (kicker `-G` default) | **Measured (THRESH-02a):** kill → `RECOVERED` p99 156.9 ms (n = 7, guest clock, counted KH-01 run, `results/kh-qemu.json`) + 129 ms = 285.9 ms, rounded up to 286 ms. Kill → `START` alone: p99 11.8 ms; the rest is the hello and the 100 ms healthy hold |
| Kick period / watchdog timeout | 50 ms / 1 s | Unchanged (WDT-01: bite at 993.9 ms) |
| HAM heartbeat (backstop) | 1 s, `hpdl` 1, `hpdh` 2 | `HAMHBEATMIN` (QNX-DOC-06) |
| Host ESC: command-staleness timeout → safe descent | < 0.5 s, proposed 300 ms | **Checked 2026-12-06: the host ESC has no such timeout today.** ESC-01 holds the last valid command for as long as the guest is silent; only `safe_state_req` and QMP `WATCHDOG` start the descent. It has to be added on the host (ESC-04) and tested without QNX (the fake guest stops sending) |
| Hand-back from safe descent | see the rule below | To build with ESC-04 |

- **Hand-back rule (HANG-01 (c), Claude's proposal):**
  1. Safe state entered on `safe_state_req` or on command staleness (tier 2): the ESC returns control to the guest **in the air** once `safe_state_req` is clear and it has received 100 consecutive fresh valid commands (200 ms at 500 Hz) with the drone's tilt under 20°. Otherwise the descent continues to the ground, and the existing landed re-arm rule (ESC-01) applies.
  2. Safe state entered on QMP `WATCHDOG` (tier 3): no hand-back in the air. The VM reset takes seconds, so the drone lands and re-arms by the ESC-01 rule.
  3. The kicker clears `safe_state_req` only after the restarted controller has sent healthy beats for 100 ms.
- **Ordering check (to repeat with measured values):** a hang is noticed by the kicker at 300 ms; it kills `flightctl` and raises `safe_state_req` at once; HAM restarts it in ms; kicks continue through the grace window, so no bite. A whole-guest stall stops the kicker, and the bite comes at most 1 s after the last kick (tier 3); the host ESC's own staleness timeout has already started the descent at 300 ms, without QNX.

**CODELAB-03 (2026-12-06, decided by Maher): the driver changes to match the codelab sentence, after the gate.**
- On Dec 9: `wdt-i6300esb` writes ECAM only at offsets 0x60 and 0x68, only at start-up, then drops its hardware permissions. The 20 unattended runs (EVID-01) are repeated that night, and the PR opens on Dec 10 (REPO-01).
- **Consequence, accepted:** arming is a 0x68 write, so the watchdog arms at driver start-up and can't be disarmed without a reboot ("nowayout" in practice, although the LOCK bit is still never set). The timeout (CONFIG at 0x60) is fixed by the start-up options. The test steps that disable or re-time the watchdog are checked and rewritten, and this is documented in the driver README and the codelab.
- If it doesn't fit by Dec 10, the sentence is reworded to say what the driver does.

**SOFIE-04 (2026-12-13, decided by Maher: "we can engineer more in SOFIE"; submission Dec 14, 11 PM): give SOFIE faults that have warning signs, and measure lead time over the watchdog. Rules fixed before any new data.**
- **Why:** SOFIE-03 showed the injected faults are instantaneous. A hang or stall that starts in one step has no warning signs, so nothing can predict it, and on overruns the MLP only matches a CPU threshold. Real systems usually degrade first (a load creeping up, a budget slowly running out).
- **Two new fault classes (in `seu-inject`, existing classes unchanged):**
  - `creep-overrun`: the controller's extra CPU work ramps linearly from 0 to past the 50 % budget over a ramp time R;
  - `creep-stall`: guest load ramps over R (busy threads at rising duty cycle on every vCPU, max priority below the controller first, then at max) until the full stall and the watchdog bite.
  - R is drawn per fault, uniform 2–6 s; the seed is recorded.
- **Features:** the existing 12 per 10 ms window, plus their change over the last 5 windows (slopes). Fixed before training.
- **Baselines, reported next to the MLP:** (1) the CPU threshold from SOFIE-03; (2) a trend rule: warn when the CPU slope over the last 5 windows exceeds a level chosen on training data only.
- **Data:** training campaign, new seed, 100 per new class + 50 per old class; held-out campaign, another new seed, 50 per new class + 25 per old class. `results/campaign-1000.json` and the SOFIE-03 files stay untouched; SOFIE-03's result stays reported.
- **Reported on the held-out set only, per class:** AUC, precision, recall, false warnings per hour of normal flight, median lead time over the kicker's detection and over the QMP `WATCHDOG` (for `creep-stall`). The MLP is called better only if it beats both baselines on held-out lead time at equal or fewer false warnings; otherwise the README says it matches them.
- **Still advisory only; never actuates.** Kill rule: if this isn't finished, tested and committed by **Dec 14, 14:00 local**, stop and report SOFIE-03 only; the video and Devpost come first.

**SOFIE-02 (2026-12-11, decided by Maher): SOFIE is back in scope, and nothing is dropped.** This replaces the Dec 9 no-go in `docs/gates/2026-12-08.md`, which applied the CLAUDE.md §8 "Dec 8" rule to the gate passing on Dec 9. CLAUDE.md §8's own rules still hold:
- the pre-check comes first: a SOFIE header for a dummy 8→16→1 MLP has no `SOFIE_common.hxx` and compiles with `qcc` for x86_64 QNX against our own `sgemm_`;
- 4–5 h time-box for the build;
- kill it, and drop it silently, if the header doesn't build on QNX within 2 h or AUC < 0.7;
- advisory only: dashboard display, **never actuates**; the watchdog alone decides;
- report precision, recall and median lead time over the watchdog on a held-out campaign, and inference time from a per-thread CPU clock;
- training data: the campaign logs (`FEATURES` events, CLAUDE.md §5.8), split by fault, never by time window.
`tether-latency` and the 30-minute fault-free flight also stay in.

**CAMP-01 (2026-12-11, Claude; Maher: "run the whole without cut"): the fault campaign, CLAUDE.md §8. Rules fixed before the run.**
- **Runner and results:** `tools/campaign/run_campaign_qemu.py`, reusing the DEMO-01 runner's plumbing; result `results/campaign-1000.json` plus one JSONL per fault. QEMU/KVM nested in WSL2. CLOCK-01, EVID-02 and PAUSE-01 apply.
- **1,000 faults, 4 classes, 250 each, in a seeded random order** (the seed is recorded):

| Class | Tier | How | Expected outcome |
|---|---|---|---|
| crash | 1 | `seu-inject once -f crash` | kicker `CTL_DIED`, a new `START`, `RECOVERED`, no bite |
| hang | 2 | `-f hang` | kicker `HANG`, kill, a new `START`, `RECOVERED`, no bite |
| overrun | 2 | `-f overrun -a 3000 -b 1500` | kicker `OVERRUN`, kill, a new `START`, `RECOVERED`, no bite |
| stall | 3 | `seu-inject stall -d 3000` | QMP `WATCHDOG` 0.8–1.5 s after the command, reset, `BOOT_CAUSE` WATCHDOG, ESC LANDED, re-arm, back at (0, 0, 1) |

- **Endpoints, defined:**
  - detection = fault command (host clock) → the detecting event (kicker `CTL_DIED`/`HANG`/`OVERRUN`, or QMP `WATCHDOG`);
  - reaction = detection → ESC SAFE (or "no SAFE needed" for crashes that recover inside the staleness window);
  - recovery = detection → kicker `RECOVERED` (tiers 1–2), or → back within 0.10 m of (0, 0, 1) after the re-arm (tier 3).
- **Fault spacing:** the next fault waits until the system is back in GUEST and hovering, plus 5 s, so faults never overlap and the kicker's 10 s window never fills.
- **Reported per tier:** n, p50, p99 and max for each endpoint; outcome counts; for each class, the rule-of-three 95 % upper bound on the failure rate (3/n when there are 0 failures, otherwise the exact count); tier-1/2 faults that escalated to a bite (target 0); VM stalls; guest pauses.
- **A fault "fails"** when its expected outcome isn't met within 30 s (tiers 1–2) or 120 s (tier 3). Failures are counted and kept, never retried or dropped. The campaign stops early only if the guest doesn't come back within 300 s.

**CAMP-01 result (2026-12-11, Claude): 1,000 of 1,000 faults passed.** `results/campaign-1000.json`, seed 42, runner at `11568f4`, one session, 12,340 s from the first fault to the last. QEMU/KVM nested in WSL2: compare these numbers, don't read them as absolute. All times are ms on the host monotonic clock (CAMP-01 endpoints), nearest-rank percentiles.

| Tier (n) | Detection p50 / p99 / max | Reaction p50 / p99 / max | Recovery p50 / p99 / max |
|---|---|---|---|
| 1, crash (250) | 32.7 / 41.0 / 43.7 | no SAFE needed (250) | 137.0 / 162.0 / 165.0 |
| 2, hang and overrun (500) | 393.7 / 1680.8 / 1726.0 | -1.0 / -0.05 / -0.03 | 150.0 / 163.9 / 166.0 |
| 3, stall (250) | 985.5 / 1035.3 / 1070.6 | 0.02 / 0.05 / 0.07 | 25482 / 26971 / 27376 |

- **Tier 2 by class, detection p50 / max:** hang 334.2 / 393.7; overrun 1210.5 / 1726.0.
- **Negative reaction** is signed and expected for tier 2: the ESC entered SAFE before the kicker logged the detection.
- **Failures:** 0 in each class of 250, so the rule-of-three 95 % upper bound on the failure rate is 1.2 % per class.
- **Tier-1/2 escalations to a bite:** 0 (target 0). Interrupted observations: 0.
- **VM stalls over 100 ms (EVID-02):** none flagged.
- **Gaps of 5 host steps or more (PAUSE-01):** 765 `fault_gap`, 252 `bite_reboot`, 186 `guest_pause` (the longest 31 steps).
- **PC power:** the laptop entered Modern Standby once, from 14:01:52 to 14:01:55 UTC (3.4 s, screen off, no sleep state; Windows System log), with the plugged-in sleep timeout still at 5 minutes. No fault failed and no VM stall was flagged. A keep-awake process was added after it; no further standby event.
- The per-fault journal (`results/raw/campaign-42.jsonl`) is kept locally and not committed.

**FLIGHT-01 (2026-12-11, Claude): the 30-minute fault-free flight (EVID-01 (b)). Rules fixed before the run.** Runner `tools/flight30/run_flight30_qemu.py`, result `results/flight30-qemu.json`, one run, QEMU/KVM nested in WSL2, every option at its default.
- **Setup:** the campaign's session (one clean image, the DEMO plant, kicker, HAM and `flightctl` started as in CAMP-01). No fault is injected. The window starts when the system is back in GUEST and hovering (the campaign's own ready test: 5 s of hover) and lasts 1,800 s on the host monotonic clock.
- **Pass:** every one of these counts is 0 over the window: `flightctl` `START` (a HAM restart), kicker `CTL_DIED`/`HANG`/`OVERRUN`/`RECOVERED`, kicker `KICKS_WITHHELD`, QMP `WATCHDOG` and `RESET`, ESC safe-state entries, and ESC mode changes of any kind; and the full 1,800 s was observed.
- **Reported, no limit:** the largest distance from (0, 0, 1) and the largest tilt over the window; VM stalls over 100 ms (EVID-02); command gaps of 5 or more host steps (PAUSE-01). A flagged stall stays in the run. A failure is kept and reported; the run is not repeated until the failure is understood and Maher decides.

**LAT-01 (2026-12-11, Claude): `tether-latency`, cyclictest-style (CLAUDE.md §8, plan C3). Rules fixed before the run.** Tool `tools/latency/tether_latency.c`, runner `tools/latency/run_latency_qemu.py`, result `results/tether-latency.json`. One boot, six conditions, one run each. QEMU/KVM nested in WSL2: comparisons only.
- **Measurement:** a `SCHED_FIFO` priority-100 thread sleeps with `clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME)` at 1 kHz for 60 s. Wake-up error = the time after the sleep minus the deadline, on the **guest** `CLOCK_MONOTONIC` only (CLOCK-01). Reported per condition: min, average, p50, p99, p99.9, max (µs), and the counts of errors over 100 µs, 1 ms and 100 ms.
- **Conditions:** idle, host stress, guest stress, each with the timer thread unpinned and pinned to CPU 1 (QEMU `-smp 2`). Host stress = 20 busy-loop processes on the WSL host (stress-ng is not installed; same intent). Guest stress = 4 busy `SCHED_RR` threads at priority 10 inside QNX.
- **No limits.** A condition "passes" when it reports at least 59,000 of 60,000 samples with the pinning and stress it was asked for; the run passes when all six do. Errors over 100 ms are flagged as VM stalls (EVID-02) and stay in the sample.
- **Known limit:** the QNX clock tick here is 1 ms (`clock-tick`), so a 1 kHz sleep wakes up to about one tick late; this is part of what is measured.

**FLIGHT-01 result (2026-12-13, Claude): PASS.** `results/flight30-qemu.json`, runner at `592173e`, 1,800 s of hover observed (host clock), QEMU/KVM nested in WSL2. All seven false-recovery counts are 0. Largest distance from (0, 0, 1) 0.031 m, largest tilt 0.0°. No VM stall over 100 ms. 34 command gaps of 5 to 15 host steps: the result file labels them `fault_gap` because the runner reused the campaign's labeller; no fault was injected, so they are guest pauses (PAUSE-01). The runner now labels them so.

**LAT-01 result (2026-12-13, Claude): 6 of 6 conditions, 60,000 samples each.** `results/tether-latency.json`, QEMU/KVM nested in WSL2, comparisons only. Wake-up error in µs on the guest clock:

| Condition | min | avg | p50 | p99 | p99.9 | max | > 1 ms |
|---|---|---|---|---|---|---|---|
| idle, unpinned | 0.3 | 416 | 374 | 1070 | 1490 | 14992 | 976 |
| idle, pinned | 0.7 | 411 | 390 | 1017 | 1420 | 5025 | 709 |
| host stress, unpinned | 0.4 | 518 | 491 | 998 | 4442 | 23661 | 546 |
| host stress, pinned | 0.4 | 467 | 416 | 1002 | 4837 | 27054 | 614 |
| guest stress, unpinned | 84.8 | 562 | 498 | 824 | 943 | 3591 | 25 |
| guest stress, pinned | 227.7 | 296 | 238 | 525 | 627 | 1149 | 2 |

Typical error sits within the 1 ms clock tick. Host stress lengthens the tail (p99.9 and max). Guest stress gives the shortest tail; the likely reason is that busy vCPUs don't halt, so no wake-up from halt is paid (not measured separately). No error over 100 ms. No standby event in the Windows System log during either run; the laptop was held awake by a keep-awake process.

**SOFIE-03 (2026-12-13, Claude): the predictor's data, labels and scores, fixed before any training data was looked at.**
- **Pre-check (CLAUDE.md §8): PASS** (`tools/sofie/precheck/`, commit `07d7bbe`). SOFIE is compiled from a ROOT master checkout without building ROOT.
- **Data:** `FEATURES` windows (10 ms, `flightctl -F`) from two campaigns run for this: training = 400 faults, seed 7; held-out test = 100 faults, seed 11, run after the model is fixed. `results/campaign-1000.json` is not touched. Times are host read times (one clock, CLOCK-01).
- **Target, a deadline miss that is coming:** a window is positive if it lies after the fault reached the controller (`FAULT_RX`, or `STALL_BEGIN` for a stall) and before the detection (kicker `OVERRUN`/`HANG`, or QMP `WATCHDOG`). Crashes are not deadline misses: their windows are negatives. Windows from the detection to 1 s after it are left out. Everything else is negative.
- **Known limit, stated up front:** a hung or stalled controller emits no windows, so for hangs and stalls there may be nothing to warn from. They stay in the event counts.
- **Inputs (12):** `cpu_permille`, `passes`, `passes_at_low_prio`, `frames`, `timeouts`, `max_interarrival_us` of the current window, and their means over the last 10 windows of the same controller process. **Model:** 12→16→1 MLP (ReLU, sigmoid), numpy, seed 1; input scaling folded into the first layer.
- **Scores on the held-out campaign:** window AUC (**drop the predictor if < 0.7**). A warning is a run of windows with p ≥ threshold; the threshold is the one with the best window F1 on the training data. Precision = warnings followed by a deadline-miss detection within 2 s. Recall = deadline-miss faults with a warning before their detection, total and per class. Lead time = detection − first warning, median over warned faults; this is lead over the software detection, which comes before any hardware bite.
- **Baseline:** the same scores for a single threshold on `cpu_permille` (best F1 on training). The MLP is only worth mentioning as far as it beats that.
- **Advisory only:** a separate binary, `flightctl-ai`, adds the model's output to its `FEATURES` events; the dashboard shows it. It never changes control, heartbeats or kicks. The tested `flightctl` stays as it is.

**SOFIE-03 result (2026-12-13, Claude): kept (held-out AUC 0.995 ≥ 0.7). It matches a simple CPU threshold.** `results/sofie-predictor.json`, QEMU/KVM nested in WSL2. Training 400 of 400 and test 100 of 100 campaign faults passed.

| Held-out (seed 11, 25 faults per class) | MLP | `cpu_permille` threshold |
|---|---|---|
| Window AUC | 0.995 | 0.995 |
| Warnings followed by a detection | 26 of 26 | 26 of 27 |
| Overrun: faults warned / median lead over kicker `OVERRUN` | 25 of 25 / 1.15 s | 25 of 25 / 1.15 s |
| Hang: faults warned | 0 of 25 | 0 of 25 |
| Stall: faults warned | 0 of 25 | 0 of 25 |

- **The MLP warns no earlier than the threshold.** On this data the information is in `cpu_permille`.
- **The lead is over the kicker's detection**, which waits on a CPU window by design; an overrun is recovered by HAM and never reaches the watchdog. Stalls are the faults that end in a watchdog bite, and they get no warning, so there is **no lead over the watchdog**.
- **Hangs and stalls leave almost nothing to warn from:** 13 of 25 hangs and 23 of 25 stalls emit no `FEATURES` window before detection (12 and 2 windows in total). Their per-class AUCs rest on that handful and are not claimed.
- **On QNX:** `flightctl-ai` built by `q++`; mean inference 205–223 ns of guest thread CPU time (10,000 calls at each of 4 starts, including HAM restarts); 3 injected overruns gave 3 dashboard warnings.

**CODELAB-04 (2026-12-09, decided by Maher): CODELAB-03's fallback is taken, so the codelab sentence is reworded and the driver doesn't change.**
- **The reworded sentence:** the driver writes 0x60/0x68 only while handling `WDT_SET_TIMEOUT` / `WDT_ENABLE` / `WDT_DISABLE`, and only the kicker's user can open `/dev/wdt0` (0600). The driver keeps its I/O privilege. The controller gets EACCES on `/dev/wdt0` and EPERM on the hardware (KH-01).
- **Why:** Gemini's change (branch `codelab-03-driver`, host tests pass, not built with qcc, not run on QNX) arms the watchdog at driver start-up. Every boot then bites unless the kicker starts within one timeout (about 1 s). Fixing that means a new boot order, every QEMU runner changed, and the driver's 20 runs and the gate's 3 runs repeated. That didn't fit before the Dec 10 cut-off.
- **Main keeps the driver that passed 20 of 20 and the gate.** The codelab names the stricter design and its catch.

**SCHED-06 (2026-12-06, decided by Maher): the scheduling fix for `flightctl`, time-boxed to 3 h.**
1. Prove the hypothesis first: show that the drop to priority 10 (FC-02 step 5) coincides with exhausted sporadic replenishments.
2. Fix: raise `sched_ss_max_repl` and/or tune the replenishment period and budget; rerun all 11 FC-02 steps.
3. If it still fails: one devctl per cycle that hands back the commands and waits for the next state (every `MsgSend` is a block). That is a driver change, so the driver suite reruns too.
4. If the time-box runs out: `SCHED_FIFO` 40, keeping overrun detection on the per-thread CPU clock. The README says so honestly.

- **The hypothesis (Claude):** each control pass blocks at least twice (`TETHER_WAIT_FRAME`, then `TETHER_PUT_CMD`; every devctl is a `MsgSend`), plus once more on every event it sends. Every block of a sporadic thread schedules one replenishment, due one period (2 ms) later. At 500 Hz that is 2 or more pending replenishments per 2 ms in normal running, and more after any jitter, so the limit of 4 (`-M 4`) is reached now and then, and QNX then runs the thread at its low priority (10) until a replenishment arrives. The CPU budget itself (500 µs per 2 ms) is not the limit.
- **Proof runs, rules fixed before they run (2026-12-06).** Each run is FC-02 steps 4 and 5 only (45 s hover from QNX, same set-up), with `-F` so `flightctl` writes a `FEATURES` event every 10 ms (`passes`, `passes_at_low_prio`, `cpu_permille`). Only the scheduling options change:

| Run | Options | Purpose |
|---|---|---|
| P1 | `-s sporadic -B 500 -R 2000 -M 4` (the FC-02 defaults) | Reproduce |
| P2 | as P1 but `-M 32` (or `SS_REPL_MAX` if lower, at least 16) | Only the replenishment limit changes |
| P3 | as P1 but `-B 1500` | Only the budget changes |
| P4 | `-s fifo -P 40` | Reference without sporadic scheduling |

  - **CONFIRMED** if all four hold:
    1. P1: `passes_at_low_prio` ≥ 1 % of `passes`;
    2. P2: `passes_at_low_prio` ≤ 0.1 % of `passes`;
    3. P1: the 99th percentile of the `FEATURES` `cpu_permille` is ≤ 150 (the thread uses at most 60 % of its 250-permille budget share, so the budget isn't what runs out);
    4. P3: `passes_at_low_prio` ≥ half of P1's rate (more budget doesn't help).
  - **REJECTED** if 2 or 3 fails. Anything else is **INCONCLUSIVE** and is reported as such.
  - Reported, no limit: `missed_frames` (% of steps after arming) for all four runs; the pidin snapshot (step 5) for all four. If P4 (FIFO) also misses more than 1 % of steps, the late commands have a second cause, not the priority drop.
  - VM stalls over 100 ms are flagged in each run (EVID-02).
  - Result in `results/fc-sched-proof.json`, one run each, QEMU/KVM nested in WSL2.
- **Then the fix:** if CONFIRMED, the default `-M` becomes the P2 value (README updated), and all 11 FC-02 steps rerun. If not, the next option in the list above.
- **Result (2026-12-06, `results/fc-sched-proof.json`, one run each, QEMU/KVM nested in WSL2): CONFIRMED, all four rules hold.**

| Run | Low-priority passes | `cpu_permille` p99 | Step 5 (pidin) | Step 4 `missed_frames` |
|---|---|---|---|---|
| P1 `-M 4` | 10.9 % | 9 | priority 10 | fail |
| P2 `-M 32` | **0 %** | — | **40 sporadic** | fail |
| P3 `-B 1500 -M 4` | 11.7 % | — | 40 (snapshot luck) | fail |
| P4 FIFO 40 | 0 % (no sporadic) | — | 40 FIFO | fail (1.75 %) |

  - SDP 8.0.6 `limits.h`: `_POSIX_SS_REPL_MAX` 4, `SS_REPL_MAX` `USHRT_MAX`. The QNX 8.0 `sched_param` page says one replenishment is scheduled per blocking operation, and the thread drops to its low priority after that many blocks.
  - The thread uses about 1 % of its CPU (p99 9 permille), so the budget never ran out: the replenishment count did.
  - **Fix: the default `-M` becomes 32.**
  - **Step 4 still fails in all four runs, FIFO included**, so the late commands have a second cause that is not the scheduler. Being analysed (`missed_frames_analysis` in the same file) before any change. `events_dropped` was also non-zero in all four runs: `-F` writes a `FEATURES` event every 10 ms, which these runs needed and step 4 doesn't use.
- **What step 4's `missed_frames` are (2026-12-06, `missed_frames_analysis`, a per-step host trace of one rerun each of the P2 and P4 settings; host clock and sim time, never mixed with guest time):**

| | P2 `-M 32` | P4 FIFO 40 |
|---|---|---|
| ESC `missed_frames` (a host step where the last fresh command is ≥ 2 ms old) | 1.01 % (451) | 2.23 % (996) |
| …of which the command was exactly 2 ms old, i.e. one host step late | 379 (84 %) | 935 (94 %) |
| Host steps with a command ≥ 3 ms old | 0.161 % | 0.136 % |
| Frames never answered (the GATE-01 / DEVP-01 measure) | 0.174 % (39) | 0.147 % (33) |
| Command age at acceptance | 0 frames in all but 1 | — |
| Gaps of 5 steps or more (real guest pauses) | 7 (10–17 ms) | 5 (5–22 ms) |
| VM stalls over 100 ms | none | none |

  - **Two causes.** Most "misses" are one-step jitter: the driver polls on QNX's own 1 ms tick, the host steps on its own 1 ms clock, and the two drift (GATE-01), so a command sometimes lands just after the host step that would have read it. The rest are a few real guest pauses of 10–22 ms per 45 s run (cause not found yet; some are 10.0 s apart on the guest clock, others aren't). Neither is the scheduler.
  - **The FC-02 step-4 rule counts the jitter.** "`missed_frames` ≤ 1 %" uses the ESC's ≥ 2 ms count, which treats a command 1 ms late as missed. Claude wrote that rule; it doesn't measure what it was meant to (lost frames).
  - **Proposed (Claude), waiting for Maher's decision (FC-02a), because it changes a rule after the results were seen:** step 4 passes when (1) frames never answered ≤ 1 % and (2) host steps with a command ≥ 3 ms old ≤ 1 %. The ESC's ≥ 2 ms count is still reported, without a limit. Both reruns would pass (0.17 % / 0.16 % and 0.15 % / 0.14 %). The 10–22 ms guest pauses stay an open item; they are far below the kicker's 300 ms and the ESC's 300 ms.

**FC-03 (2026-12-06; specified by Claude, written by Gemini, reviewed by Claude): flightctl for the kicker and HAM.**
- Defaults: `-M 32` (SCHED-06), `-W 1000` ms CPU window (THRESH-02).
- Sends the kicker hello (`include/tether_kicker.h`) on every new kicker connection before the first beat; the first connection is now made after the privilege drop, so the kicker sees the controller's own uid.
- With `-H`: `ham_connect`; `ham_attach_self`, retried once after `ham_detach_name` on EEXIST; `CONDDEATH` → `ham_action_restart` with the full path (from `/proc/self/exefile`) and the original arguments; `CONDHBEATMISSEDHIGH` → `ham_action_execute` of `-K` (default `/proc/boot/slay -s KILL flightctl`); all with `HREARMAFTERRESTART` (SDP 8.0.6 `ha/ham.h` line 23). One `HAM_SETUP` event; a HAM failure no longer stops flightctl, because the kicker is the primary hang path. Behaviour across restarts is still to be verified on QNX.
- Host tests: 277 checks (a new pure helper builds the restart line); `qcc -Wall -Wextra -Werror` builds against SDP 8.0.6.

**KH-01 (2026-12-06, Claude): the first QEMU run of kicker + HAM + flightctl together. Pass rules fixed before the run.** Runner `apps/kicker/test/run_kh_qemu.py`, result `results/kh-qemu.json`, one run, QEMU/KVM nested in WSL2. Times across guest and host follow CLOCK-01; every number names its clock. VM stalls over 100 ms are flagged (EVID-02).
- **Set-up:** image with `ham`, `slay`, `kicker`, `flightctl`, `seu-inject`, `wdtctl`. `wdt-i6300esb -u K -g K` (K = a kicker user); `devp-ivshmem` with a group both K and the flightctl user F belong to; `kicker -u K -g K -c F`; `flightctl -H -u F -g F` (default options otherwise); host `sim_bridge --publish-every 2` with the defaults (ESC staleness 300 ms on) and the QMP socket. Faults 5 s apart unless a step says otherwise, so the kicker's limit (more than 3 recoveries in 10 s) is only reached in step 6.

| # | Step | Pass rule |
|---|---|---|
| 1 | Start-up | kicker `LEAST_PRIV` ok (io_errno 1), `BOOT_CAUSE` NORMAL; flightctl `HAM_SETUP` ok with death/restart/hb/kill all `added`; `KICKER_CONNECTED` hello:true; kicker `CTL_REGISTERED` with flightctl's pid; `WDT_ARMED` ok, armed 1; ESC reaches GUEST |
| 2 | Steady flight 20 s | no kicker HANG / OVERRUN / CTL_DIED / KICKS_WITHHELD, no QMP `WATCHDOG`, ESC `safe_entries` 0 |
| 3 | CRASH ×3 (`seu-inject -f crash`) | each: kicker `CTL_DIED` (tier 1), a new flightctl `START` with a new pid within 2 s (guest), its `HAM_SETUP` ok (conditions `added` or `exists`), `CTL_REGISTERED` with the new pid, `RECOVERED`; no QMP `WATCHDOG` |
| 4 | HANG ×3 (`-f hang`) | each: kicker `HANG` (tier 2) with beat_age ≥ 300 ms, `SAFE_REQ_SET` ok, `CTL_KILL_REQ` ok, ESC SAFE (`guest_safe_state_req` or `esc_cmd_stale`, KH-01a; the reason is reported), a new `START` within 2 s of the kill (guest), `RECOVERED`, `SAFE_REQ_CLEARED`, then ESC back in GUEST (`handback_in_air`, or `rearmed_fresh_cmds` if it landed) within 5 s (host); no QMP `WATCHDOG` |
| 5 | OVERRUN (`-f overrun -a 3000 -b 1500`) | kicker `OVERRUN` (tier 2), kill, restart, `RECOVERED`; no QMP `WATCHDOG` |
| 6 | Too many recoveries → tier 3 | 4 crashes 1 s apart: kicker `KICKS_WITHHELD` reason `too_many_recoveries`; ESC SAFE within 300 ms of it (host clock); QMP `WATCHDOG` 0.8–1.5 s after the kicker's last kick (host clock via sync); the VM resets |
| 7 | Second boot | the kicker started from boot with `-b 10000` (so it never catches a hang; everything else as in step 1): its `BOOT_CAUSE` is WATCHDOG; flightctl's `HAM_SETUP` ok; `WDT_ARMED` ok; ESC back to GUEST; as F, `open("/dev/wdt0")` fails with EACCES |
| 8 | HAM backstop | `-f hang` → flightctl killed by HAM's `hb_missed` action and restarted within 5 s of the hang (guest); kicker sees `CTL_DIED` then `RECOVERED`; no QMP `WATCHDOG` |
| 9 | Kicker death (KD-01) | as root, `slay -s KILL kicker`: flightctl keeps flying (`KICKER_LOST`, commands still fresh at the host, ESC stays GUEST until the bite); QMP `WATCHDOG` 0.8–1.5 s after the kill command (host clock; the last kick is at most one kick period, 50 ms, before the kill); ESC SAFE with reason `qmp_watchdog` within 300 ms of the QMP event (host clock) and no hand-back in the air; the VM resets; after the reboot the kicker's `BOOT_CAUSE` is WATCHDOG |

- **Order (changed before the run, 2026-12-06, Claude):** the first plan restarted a running kicker for the HAM-backstop step. Restarting the kicker on an armed watchdog is a kicker death (KD-01): the driver never disarms on exit, so it would bite or race the bite. So a kicker is never restarted during the run. Steps 1–6 run on the first boot and end in a bite. Steps 7–9 run on the second boot with the kicker started with `-b 10000`, and step 9 ends in the second bite. One boot cycle for the HAM backstop, one for each bite.
- **Reported, no limit:** per fault: injection → detection and injection → `RECOVERED` (kicker) and → first fresh command at the host (host clock); the restart time `CTL_DIED`/`CTL_KILL_REQ` → new `START`, with n, p50, p99 and max over steps 3–5. **The grace window (THRESH-02) is then set from that p99 + 129 ms.** Also the number of tier-2 faults that escalated to a bite (HANG-01 (e); target 0).
- Expected to be found and fixed on the way (not a failed step if fixed before the counted run): the exact `/proc/self/exefile` behaviour, where `slay` lives in the image, and whether HAM's restarted flightctl re-attaches cleanly.

**KH-01 rehearsals (2026-12-06, WSL2 session; three rehearsals, none counted; QEMU/KVM nested in WSL2).**
- **Results:** steps 1, 2, 3, 5, 6 and 8 pass in rehearsals 2 and 3 (step 6 failed in rehearsal 1 because of the runner's own pacing, now fixed). Steps 4, 7 and 9 fail. No VM stall over 100 ms, and no sleep event in the Windows System log during the runs.
- **Step 4 fails by design (waiting for Maher):** the rule asks for ESC SAFE with reason `guest_safe_state_req`. The ESC's own 300 ms staleness (`esc_cmd_stale`, ESC-04) fires first in 8 of 9 hangs, 0.1–68 ms before the kicker's `HANG`. The kicker's `HANG` comes 301–342 ms after the last beat (one 50 ms tick of granularity). Every other step-4 condition held in all nine.
- **A stale `safe_state_req` survives the bite (fixed, decided by Claude):** tier 3 raises the flag, nothing clears it, and the shared memory outlives the VM reset. So in boot 2 the ESC never re-arms, which breaks step 7 ("ESC back to GUEST") and the "fresh commands", "reason `qmp_watchdog`" and "within 300 ms" parts of step 9. A read-only peek showed the flag at 1 at the bite, after the reboot and before the step-9 kill.
  - **Fix:** the kicker, the flag's only writer, clears it once at start-up (one `TETHER_SET_FLAGS` write, event `SAFE_REQ_INIT` with the old value). This is safe because after a tier-3 reason the ESC lands first and re-arms only on the ground (ESC-04).
  - **Rejected:** clearing it in `devp-ivshmem` (a driver change, so the driver suite would rerun) or from the host on the QMP `RESET` (the host would be writing a guest-owned field).
- **Found and fixed on the way (allowed classes, reviewed by Claude):**
  - `slay` is at `/system/bin/slay` in the mkqnximage image, not `/proc/boot`, so flightctl's `-K` default changed. The HAM backstop (step 8) passes with the default.
  - `ham` and `hamctrl` aren't in the default image; they now come from the SDK target's `usr/sbin` (`scripts/build-image.sh`).
  - A literal `\n` in `apps/flightctl/Makefile` HDRS, from FC-03, is fixed.
- **flightctl's new right (QNX-DOC finding, measured):** a non-root flightctl couldn't send its beat pulse to the kicker, which runs as another uid.
  - **Evidence:** `MsgSendPulse`, `flightctl_qnx.c:1310`, failed with EPERM; `KICKER_LOST` `errno` 1 every 125 ms, exploration boot.
  - **Fix:** flightctl grants itself `PROCMGR_AID_CONNECTION` in the non-root domain, locked, while still root, and adds nothing else.
  - **Still holds:** the later deny+lock call succeeds; `LEAST_PRIV` reads `io_errno` 1, `wdt_errno` 13, `ok` true; as F, `/dev/wdt0` gives EACCES.
- **Restart time (rehearsal 3, guest clock):** `CTL_DIED`/`CTL_KILL_REQ` → new `START`, n = 7, p50 6.8 ms, p99 12.3 ms, max 12.3 ms. No tier-2 fault escalated to a bite. Not the THRESH-02 value: that comes from the counted run.

**KH-01 result (counted run, 2026-12-07, WSL2 session, commit f1853db, `results/kh-qemu.json`; QEMU/KVM nested in WSL2, one run, default `-G 1000`): 9 of 9 steps PASS.**
- **Nothing unexpected:** no QMP events outside the two planned bites, and no VM stall over 100 ms.
- **Tier-2 faults that escalated to a bite: 0 of 5** (HANG-01 (e)).
- **Restart time** (`CTL_DIED`/`CTL_KILL_REQ` → new `START`, steps 3–5, guest clock): n = 7, p50 10.2 ms, p99 11.8 ms.
- **Kill → `RECOVERED`** (steps 3–5, guest clock): n = 7, p50 150.1 ms, p99 156.9 ms, min 131.6 ms. It is dominated by the kicker's 100 ms healthy hold. Step 8 (HAM backstop): 141.2 ms.
- **Step 4:** the winning ESC reason was `esc_cmd_stale` in all 3 hangs, 2.0–46.0 ms ahead of the kicker's `SAFE_REQ_SET` (host clock). The kicker's `HANG` came at beat ages of 302–348 ms.
- **Step 6:** `KICKS_WITHHELD` → QMP `WATCHDOG` 978.1 ms (guest→host via sync). The ESC was SAFE (`guest_safe_state_req`) 0.1 ms before the kicker's event was read.
- **Step 9 (KD-01):** kill command → QMP `WATCHDOG` 1010.1 ms (host clock). The controller kept sending fresh commands until the bite. The ESC went SAFE (`qmp_watchdog`) 0.05 ms after the event, with no hand-back in the air, and after the reboot the boot cause read WATCHDOG (raw 0x1200).
- **Command gaps:** every gap of 5 or more host steps was a fault gap (crash about 36 ms, hang 650–697 ms, overrun 348 ms). No unexplained `guest_pause` appeared in this run.
- **Grace window set:** 286 ms (THRESH-02 table), the kicker's new `-G` default.
  - **Consequence:** the kicker's "raise the flag 300 ms after a death" rule (`flag_after_death`, default 300 ms) can no longer fire, because the grace ends first.
  - **What covers it:** after a crash the ESC's own 300 ms staleness timeout starts the descent instead. If the controller isn't back healthy within 286 ms, the kicker stops kicking and the watchdog bites.
  - **Checked:** the KH-01 repeat with the 286 ms grace passed 9 of 9, with no `grace_expired` (block below).

**FC-02 rerun and KH-01 repeat (counted, 2026-12-07, WSL2 session, commit b48226b; QEMU/KVM nested in WSL2, one run each).**
- **FC-02 rerun under FC-02a: 11 of 11 PASS** (`results/fc-qemu-rerun.json`). The first run (3 of 11, `results/fc-qemu.json`) stays on record.
  - Defaults: `-M 32`, `-W 1000`; ESC staleness 300 ms on.
  - Step 4, the FC-02a measures:
    - frames never answered: 16 of 22,387 (0.07 %);
    - host steps with a command ≥ 3 ms old: 12 of 44,782 (0.03 %), the oldest 4 ms.
  - Step 4, reported only: the ESC's ≥ 2 ms `missed_frames` was 1,298 (2.90 %), higher than in the traced reruns (1.01 %). It is one-step jitter, as FC-02a says.
  - Step 5: the control thread is at priority 40, sporadic. The SCHED-06 fix holds.
  - No VM stall over 100 ms and no QMP events.
  - Gaps of 5 host steps or more: 7. Six are fault gaps and one is a `guest_pause` of 5 ms in step 4 (PAUSE-01).
- **KH-01 repeat with the 286 ms default grace: 9 of 9 PASS** (`results/kh-qemu-g286.json`).
  - No `grace_expired`, and 0 of 5 tier-2 faults escalated to a bite.
  - Kill → `RECOVERED` (steps 3–5, guest clock): n = 7, p50 150.0 ms, p99 150.1 ms, max 150.1 ms, under the 286 ms grace by 136 ms.
  - Step 4: `esc_cmd_stale` won all 3 hangs again, 11–39 ms ahead of the kicker.
  - No VM stall over 100 ms and no unexpected QMP events.
- **Items 1–3 of the order are done** (the KH-01 test, the grace window, the 11-step rerun). Next: the stall tool (STALL-01), then the fault script and the scripted demo.

**DEMO-01 (2026-12-07, Claude): the scripted demo and the end-to-end gate (CLAUDE.md §6–§7). Pass rules fixed before the run.**
- **Runner and results:** `tools/demo/run_demo_qemu.py`, the "fault script". It is a host orchestrator over the guest console or SSH and QMP, reusing the KH-01 runner's plumbing. One JSON per run in `results/demo-qemu-N.json`. QEMU/KVM nested in WSL2. Times follow CLOCK-01; VM stalls over 100 ms are flagged (EVID-02); gaps are labelled (PAUSE-01).
- **Set-up:** the same image, users and start-up as KH-01 step 1, with every option at its default (kicker grace 286 ms, `flightctl -H`, ESC staleness 300 ms). Faults are 5 s apart.
- **Gate:** **3 runs in a row, each passing every step.** A failed run resets the count. Every run is reported, failed ones included.

| # | Step | Pass rule |
|---|---|---|
| 1 | Fly | as KH-01 step 1; then 10 s of hover: ESC GUEST, position within 0.10 m of (0, 0, 1), tilt < 5°, no kicker HANG / OVERRUN / CTL_DIED / KICKS_WITHHELD, no QMP `WATCHDOG` |
| 2 | Crash → HAM restart | `seu-inject once -f crash`: kicker `CTL_DIED` (tier 1); a new flightctl `START` with a new pid within 2 s (guest); `RECOVERED`; ESC back in GUEST within 5 s (host); 10 s later within 0.25 m of (0, 0, 1); no QMP `WATCHDOG` |
| 3 | Hang → kill → HAM restart | `-f hang`: kicker `HANG` (tier 2); ESC SAFE (`guest_safe_state_req` or `esc_cmd_stale`, KH-01a); kill, a new `START` within 2 s (guest), `RECOVERED`, `SAFE_REQ_CLEARED`; ESC back in GUEST within 5 s (host); 10 s later within 0.25 m of (0, 0, 1); no QMP `WATCHDOG` |
| 4 | Stall → bite | as root, `seu-inject stall -d 3000`: STALL-01's rule (QMP `WATCHDOG` 0.8–1.5 s after the host sends the command; ESC SAFE with reason `qmp_watchdog`, by entry or upgrade, within 300 ms of the event); `STALL_BEGIN` seen at the host; QMP `RESET` follows |
| 5 | Safe descent | the ESC reaches LANDED (`safe_descent_landed`) within 30 s of the bite (host); during the descent `unsafe_cmds` stays 0 and tilt stays < 20°; no hand-back in the air |
| 6 | Reboot, "last reset: WATCHDOG" | the guest boots again; kicker `BOOT_CAUSE` WATCHDOG (raw 0x1200), `SAFE_REQ_INIT` ok, `WDT_ARMED` ok; flightctl `HAM_SETUP` ok, `KICKER_CONNECTED`; the dashboard's reset banner shows WATCHDOG (from the event log) |
| 7 | Resume | the ESC re-arms on the ground (`rearmed_fresh_cmds`), and within 20 s of the re-arm the drone is back within 0.10 m of (0, 0, 1) with tilt < 5° |

- **Reported, no limit:**
  - per-step times (fault → detection → recovery, host and guest clocks);
  - stall → `WATCHDOG`; bite → LANDED; reset → `BOOT_CAUSE`; re-arm → back at (0, 0, 1);
  - the ESC's ≥ 2 ms `missed_frames`;
  - the winning ESC reason in step 3.
- **If it can't pass by Dec 10** (SCHED-07): the fallback plan applies (200-fault campaign, judge mode, README, video, Devpost, codelab PR).

**KH-01a (decided by Maher, 2026-12-06): step 4's rule changed AFTER the rehearsal data was seen.**
- **Old rule:** ESC SAFE with reason `guest_safe_state_req`.
- **New rule:** ESC SAFE with reason `guest_safe_state_req` OR `esc_cmd_stale`, and the winning reason is reported for each hang. Every other step-4 condition is unchanged.
- **Why:** the kicker (beat timeout 300 ms, checked every 50 ms) and the ESC (300 ms since the last fresh command) are independent layers with the same budget, so either may win. Either winning is the design working.
- **The rehearsals don't count;** only the counted run does.

**THRESH-02a (decided by Maher, 2026-12-06): what "restart" means in the grace window.** Grace = p99 of `CTL_DIED`/`CTL_KILL_REQ` → `RECOVERED` (guest clock) + 129 ms, measured in the counted KH-01 run over steps 3–5. That covers HAM's restart, the hello and the kicker's 100 ms healthy hold. Kill → `START` alone isn't enough: rehearsal 3 gave 12.3 ms p99, so a 141 ms grace would leave about 29 ms for everything after the hold. The counted run uses the default `-G 1000`; the measured value is set for the 11-step rerun and after.

**Decisions (Maher, 2026-12-06, after progress report 6).**

**FC-02a (decided by Maher): FC-02 step 4's frame rule, changed AFTER the results were seen.**
- **Old rule (FC-02 step 4):** `missed_frames` ≤ 1 % of the steps after arming, where `missed_frames` is the ESC's count of host steps whose last fresh command is ≥ 2 ms old.
- **Why it changed:** the ≥ 2 ms count is a leftover from the 1 kHz design. At 500 Hz (a command every 2 ms) it counts one host step of jitter, not a lost frame (SCHED-06 analysis above).
- **New rule:** step 4 passes when (1) frames never answered ≤ 1 % and (2) host steps with a command ≥ 3 ms old ≤ 1 %. Every other step-4 condition is unchanged.
- **Still reported, no limit:** the ESC's ≥ 2 ms `missed_frames`, in `results/` and in the README.
- **The original numbers stay on record:**
  - first FC-02 run: 1.63 %;
  - SCHED-06 P1–P4: all failed (P4 1.75 %);
  - traced reruns: P2 1.01 % (≥ 2 ms), 0.174 % never answered, 0.161 % ≥ 3 ms; P4 2.23 %, 0.147 %, 0.136 %.
- **Only from now on:** the traced P2/P4 reruns are NOT passes. Only the fresh 11-step rerun counts. Its runner computes both new measures for every step-4 run.

**STALL-01 (decided by Maher; source checked by Claude): how a whole-system stall is injected.**
- **Source:** the i6300esb timer runs on the virtual clock. `hw/watchdog/wdt_i6300esb.c` line 445 `d->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, i6300esb_timer_expired, d);` and line 137 `timer_mod(d->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + timeout);`. Checked by Claude on 2026-12-06 in the reference copy of the file kept in WSL2; the installed binary is QEMU 8.2.2 (`1:8.2.2+ds-0ubuntu1.18`).
- **Consequences:**
  - QMP `stop` stops the virtual clock with the VM, so the watchdog never bites while stopped. That stall tests nothing.
  - SIGSTOP on the QEMU process doesn't stop the VM's run state, so under KVM the virtual clock follows host time. The timer callback can't run while the process is stopped, so the bite fires on resume, at the wrong time.
  - **Neither is ever used to inject a stall.**
- **The method:** inject it INSIDE QNX. One busy-loop thread per vCPU (2 with `-smp 2`), each pinned to its CPU (runmask), `SCHED_FIFO` at the highest priority allowed, above every TETHER thread (kicker 45, flightctl 40), run for longer than the watchdog window (3 s). The kicker starves while the virtual clock keeps running. The tool (a `seu-inject` mode or a small separate program) is specified with the fault script.
- **Verification (rule fixed now, run when the fault script exists):** QMP `WATCHDOG` arrives 0.8–1.5 s after the host sends the stall command (host clock); the last kick comes before the stall, so the expected value is about 1 s. The ESC then goes SAFE with reason `qmp_watchdog` within 300 ms of the event (host clock), and after the reboot the kicker's `BOOT_CAUSE` is WATCHDOG. **Clarified before any run (2026-12-07, Claude):** the stall also starves `devp-ivshmem`, so the ESC's own 300 ms staleness puts it in SAFE (`esc_cmd_stale`) before the bite. "SAFE with reason `qmp_watchdog`" is therefore met by either a SAFE entry with that reason or a `SAFE_UPGRADED` to `qmp_watchdog` (ESC-04), within 300 ms of the event.
- **Documented finding:** goes in the README's "what we learned" and in the codelab.

**KD-01 (decided by Maher): what happens when the kicker itself dies.**
- **Nothing restarts the kicker, by design.** No kicks → bite → tier 3. The watchdog is the backstop for the kicker.
- **What it looks like:**
  - Until the bite, flightctl keeps flying and sending fresh commands (it logs `KICKER_LOST` and retries the connection).
  - Only the kicker raises the safe-state flag, so the ESC stays in GUEST until the QMP `WATCHDOG` event, then goes SAFE (`qmp_watchdog`, tier 3) with no hand-back in the air.
  - Death to bite: between the watchdog window minus one kick period and the window (about 0.95–1.0 s with the defaults).
- **Also:** a kicker is never restarted on an armed watchdog. Restarting it is a kicker death.
- **No new code.** One KH-01 step checks it (step 9).

**PAUSE-01 (decided by Maher): the 10–22 ms guest pauses are not chased before the gate.**
- **What they explain:** almost all unanswered frames (about 0.15–0.17 %). The counts fit: 7 pauses of 10–17 ms in the P2 rerun ≈ 35–60 frames at 500 Hz, against 39 never answered.
- **Labelled in results:** every runner that writes per-step data lists each gap of 5 host steps or more as a `guest_pause` with its length and guest time.
- **Investigated after the gate**, if there's time.

**Order (Maher, unchanged):**
1. KH-01 on QNX;
2. the grace window from the measured restart p99 + 129 ms (THRESH-02);
3. the 11-step controller rerun under FC-02a;
4. the fault script (stalls per STALL-01);
5. the scripted demo 3× for the gate.

The history clean-up force-push (REPO-01) is unchanged: ask Maher on Dec 10, with the backup bundle first.

**ESC-04 (2026-12-06; specified by Claude, written by Gemini, reviewed by Claude): the host ESC's own staleness timeout and the hand-back in the air (HANG-01 (b), (c); THRESH-02).**
- `EscModel(stale_safe_ns=...)` (off by default in the library); `sim_bridge --esc-stale-ms`, default **300 ms**, 0 = off, refused at 500 ms or more. In GUEST, a command silence of that length in sim time enters SAFE with reason `esc_cmd_stale`, independently of QNX.
- Hand-back in the air after `guest_safe_state_req` or `esc_cmd_stale` only: 100 consecutive fresh valid commands (200 ms at 500 Hz, same gap rule as arming), `safe_state_req` clear, tilt under 20°. After `qmp_watchdog` or `fake-wdt` there is no hand-back in the air; a tier-3 trigger while already SAFE upgrades the reason (`SAFE_UPGRADED`).
- Two existing `sim_bridge` tests that test the fake watchdog or hold-last now pass `esc_stale_ms=0` explicitly, and so does `tools/video/record_demo.py`, which records the tier-3 path.
- Host tests: all pass (88 Python tests); negative controls 12 of 12 caught in the new ESC logic.

**SCHED-07 (2026-12-06, decided by Maher): the gate date and the fallback.**
- The end-to-end gate's target stays **Tue Dec 8**; it may slip to **Dec 10 at the latest**.
- SOFIE keeps its own rule: no gate pass on Dec 8 means no SOFIE (PRED-01).
- **The fallback is redefined.** If the gate fails, what remains is: the 200-fault campaign, judge mode, the README, **the video, the Devpost submission and the codelab PR**. Everything else is dropped. (This replaces the cut rule in SCHED-04, CLAUDE.md section 6 and plan Part D.)

**EVID-02 (2026-12-06, decided by Maher): VM stalls in long runs are flagged, never excluded.** Every runner that reports timings flags each VM stall over 100 ms in its log and its results JSON (when, how long, which clock). Flagged runs stay in the counts. The PC stays plugged in with sleep set to "never" during long runs.

**REPO-01 unchanged (2026-12-06):** Maher is asked on Dec 10, after the git bundle backup.

**BUDGET-01 (2026-11-24, decided by Maher).** The zero-budget rule now allows credits included in Maher's Google Ultra subscription (for example Google Cloud credits). Nothing may bill beyond those credits: stop and ask first. Hardware and the QEMU/KVM-only rule are unchanged. CLAUDE.md section 1 updated.

## ENV: host environment

**ENV-01 (superseded by ENV-02 on 2026-11-24; kept as the record of what was found on 2026-11-23).** The development machine runs **Windows 11 Home 10.0.26300**, not Ubuntu.
- CPU: Intel Core i7-14650HX, 16 cores / 24 threads. RAM: 31.6 GB (under the 32 GB Screen issue threshold, but the image stays headless anyway).
- Disk: one 954 GB NVMe (GPT), 471 GB free on C:.
- VT-x is on: Windows reports a running hypervisor and VBS status 2 (running), which needs VT-x. `Win32_Processor.VirtualizationFirmwareEnabled` reads False only because the Windows hypervisor hides VMX from the root partition.
- WSL2 had no distribution and failed to start: the "Virtual Machine Platform" component was not installed (fixed by ENV-02).
- Not installed: QEMU, QNX SDP 8.0 (`~/qnx800` absent), Ubuntu.
- Installed: Python 3.12.10 (Windows), Git 2.56.0. Git's system config has `core.autocrlf=true`, so `.gitattributes` forces LF.

The plan wants native Ubuntu + KVM and avoids WSL2 for timing (Part D, Part E).

**DECISION (2026-11-24, Maher), withdrawn the same day, see ENV-02:** native Ubuntu on a **second SSD**. The laptop is an ASUS TUF Gaming F16 (FX608JMR); ASUS and a teardown list two M.2 2280 NVMe slots for this series (PCIe generation of the second slot not confirmed for this exact model). Windows stays untouched on its own disk.

**ENV-02 (2026-11-24, decided by Maher): Ubuntu 24.04 under WSL2 instead of a second SSD.** Hardware changes to the laptop were not an option, so the second-SSD plan cannot happen. TETHER's Linux host is now Ubuntu 24.04 in WSL2 on the Windows 11 box, and QEMU runs with KVM **nested** under Windows' Hyper-V. SCHED-01's dates do not change (the kill test stays on Nov 26); the day saved is buffer for the SDP install.

- **Platform (WSL).** `wsl --install -d Ubuntu-24.04`, run by Maher (the first run only enabled Virtual Machine Platform and needed a reboot; the second installed the distro). WSL 3.0.5.0, kernel `6.18.58.1-microsoft-standard-WSL2`, Ubuntu 24.04.5 LTS, 20 CPUs and 23 GB RAM visible. The existing `%UserProfile%\.wslconfig` (from another project: `memory=24GB`, `swap=32GB`, `processors=20`) was **not changed**: it has no `nestedVirtualization=false`, and nested virtualization is on by default.
- **KVM works (measured, 2026-11-24).** `/dev/kvm` is `crw-rw---- root:kvm`; `kvm_intel` is loaded. A raw-ioctl probe as root got `KVM_GET_API_VERSION` = 12, `KVM_CREATE_VM` OK, `KVM_CAP_MAX_VCPUS` = 4096. After Maher approved the group change, `kvm-ok` says "KVM acceleration can be used" and the normal user can open `/dev/kvm`.
- **Packages (Maher approved; installed as root with `wsl -u root`):** `qemu-system-x86`, `qemu-utils`, `socat`, `build-essential`, `python3-venv`, `cpu-checker`, plus Ubuntu's dependencies. The WSL user was added to group `kvm`.
- **QEMU:** `QEMU emulator version 8.2.2 (Debian 1:8.2.2+ds-0ubuntu1.18)`; gcc 13.3.0; Python 3.12.3. Machines `q35` (= `pc-q35-8.2`) and `pc` exist; devices `i6300esb`, `ivshmem-plain`, `ivshmem-doorbell` exist.
- **Smoke test, no QNX (passes).** `tools/envcheck/qmp_smoke.py` boots QEMU through `scripts/run-qemu.sh` (first time that script ran against a real QEMU; it worked unchanged) with no disk and talks QMP. Result file: `results/env-wsl2-smoke.json`.
  - `query-kvm`: `enabled: true, present: true`. `query-status`: `running`.
  - `query-pci` lists 8086:25ab and 1af4:1110.
  - `info pci` BARs match the source facts on the installed binary: i6300esb `BAR0: 32 bit memory ... [0xfebd500f]` = 16 bytes (QEMU-WDT-02); ivshmem-plain `BAR0` 256 bytes and `BAR2: 64 bit prefetchable memory 0xfe000000-0xfe3fffff` = 4 MiB (QEMU-IVSHMEM-03), with no BAR1 in plain mode (QEMU-IVSHMEM-04).
  - The command line is the plan's, with `-accel kvm -machine q35 -cpu host -smp 2 -device i6300esb -action watchdog=reset -qmp unix:... -object memory-backend-file,...,share=on,...,size=4M -device ivshmem-plain,memdev=hm`.
- **Host tests inside WSL pass:** `scripts/test-host.sh` = 65 C checks + 53 Python tests (one skipped: the Chrome video end-to-end test, because Chrome and ffmpeg are not installed in WSL; QNX work does not need them). The venv uses `mujoco==4.0.1`, numpy 2.5.5. The sim numbers match the Windows run (takeoff error 2.86 cm at 6 s, push peak 10.06 cm, and so on).
- **Working copy.** A clone in the Linux filesystem, `~/tether`, made from the Windows folder (a local clone, so no GitHub login was needed). `origin` is the GitHub URL and a second remote `win` points at the Windows folder. Reason for not working on `/mnt/c/Users/asus/Desktop/tether`: that path goes through WSL's Windows file bridge, which is slower for compiles and mmap and does not keep Linux permissions or line endings reliably; ext4 is the safer base for the QNX makefiles and `qcc`. (Not benchmarked.) Until a GitHub login exists in WSL, commits and pushes are made from the Windows folder, and `git pull win main` brings them into `~/tether`.
- **What this costs: timing.** The guest now runs inside QEMU/KVM, inside WSL2's utility VM, inside Hyper-V (VBS is on), so expect more jitter than native KVM. From now on **every timing number is labelled "QEMU/KVM nested in WSL2"** and is reported as a comparison (tier against tier, idle against stress), never as an absolute µs claim. If kill test (b) fails because of this jitter, the result is reported as it is, and the 500 Hz fallback or a different host is Maher's call. Thresholds are not loosened silently. The plan's risk "KVM or timing issues under WSL2" (TETHER_PLAN.md risk table) is therefore live. The fallbacks that do not open the laptop: Ubuntu on an external USB SSD, or a dual boot on the same disk after a backup and with the BitLocker recovery key saved.
- **Not changed:** QEMU/KVM only, x86_64, q35, zero budget, the SDP and its licence never committed.
- **Open (Maher):** CLAUDE.md sections 1, 3 and 6 and TETHER_PLAN.md (the diagram, the Nov 23-25 row and the risk table) still say native Ubuntu. A wording change is proposed in `docs/HANDOFF.md`.

**ENV-03 (2026-11-24, measured): `ivshmem-server` is not installed by Ubuntu 24.04's QEMU 8.2.2 packages.** `command -v ivshmem-server` finds nothing, `dpkg -L qemu-system-common qemu-system-x86 qemu-utils` lists no such file, and `apt-cache search ivshmem` returns nothing. So `scripts/run-qemu.sh --doorbell` stops at "ivshmem-server not found", and kill test (c) needs the server built from QEMU 8.2.2's `contrib/ivshmem-server` or the test skipped. (The Debian changelog says an old version moved the tool between packages; why it is absent now was not investigated.) (c) is optional; decide only after (a) and (b) pass.

**ENV-04 (2026-12-01, measured): QNX SDP 8.0.6 is installed in WSL at `~/qnx800`.** Maher accepted the non-commercial licence and installed it with QNX Software Center 2.0.4 for Linux. No SDP or licence file is in the repo.

- **Version.** The Software Center reports 231 packages installed on baseline "8.0 Build 141" (`com.qnx.qnx800` 8.0.0.00141T202311271501L). All 231 installed versions equal the versions pinned by `com.qnx.qnx800.patchset806` 8.0.6.00398T202611040724L (compared package by package: 231 same, 0 newer, 0 older). Size on disk 3.6 GB.
- **`qcc -V`** (after `source ~/qnx800/qnxsdp-env.sh`):
  ```
  cc: targets available in ~/qnx800/host/linux/x86_64/etc/qcc:
          12.2.0,gcc_ntoaarch64le_gpp
          12.2.0,gcc_ntox86_64_cxx
          12.2.0,gcc_ntoaarch64le
          12.2.0,gcc_ntox86_64_gpp
          12.2.0,gcc_ntox86_64   (default)
          12.2.0,gcc_ntoaarch64le_cxx
  ```
- **Test build.** A small program using `ChannelCreate()` builds with `-Wall -Werror`. `file` reports `ELF 64-bit LSB pie executable, x86-64, ... interpreter /usr/lib/ldqnx-64.so.2` for `-Vgcc_ntox86_64`, and the ARM aarch64 equivalent for `-Vgcc_ntoaarch64le`. The programs were not run (no guest yet).
- **Present:** host `qcc`, `q++`, `mkqnximage`, `mkifs`; x86_64 target `procnto-smp-instr`, `pci-server`, `pci-tool`, `tracelogger`, `slog2info`, `slogger2`, `devc-ser8250`, `io-sock`, `sshd`, `pidin`, `libpci.so`, `libslog2.so`; headers `pci/pci.h`, `sys/neutrino.h`, `sys/resmgr.h`, `sys/iofunc.h`, `sys/slog2.h`, `sys/trace.h`, `sys/procmgr.h`, `hw/inout.h`.
- **The High Availability Manager is a separate add-on, not part of the default install.** The first check found no `ham`, `hamctrl`, `ham.h` or `libham` in `~/qnx800`. The package catalogue lists it as "QNX SDP 8.0 High Availability Manager" (`com.qnx.qnx800.target.os_services.ham`, 0.0.2.02005T202411230033L), not pinned by patch set 806. Maher added it on 2026-12-02 from the Software Center's Install New Packages list (233 installed units after).
  - **Now present** (x86_64 and aarch64le): `usr/sbin/ham`, `usr/sbin/hamctrl`, `usr/lib/libham.so.2`, `libham.a`; header `usr/include/ha/ham.h`.
  - **Test build.** A program that includes `<ha/ham.h>` and calls `ham_connect(0)` compiles and links with `-lham` for both targets. Not run.
  - **Names in the header:** `ham_connect`, `ham_disconnect`, `ham_attach`, `ham_attach_self`, `ham_condition`, `ham_condition_remove`, `ham_action_restart`, `ham_action_heartbeat_healthy`, `ham_heartbeat`. VERIFY-QNX-10 stays open for signatures and behaviour.

**ENV-05 (2026-12-02, measured): the QNX 8.0.6 image builds and boots on q35 under KVM in WSL2, and the environment exit check passes.** `results/env-qnx-boot.json` (`python3 tools/envcheck/qnx_boot_check.py`, from a clean `./tether build`).

- **Build.** `./tether build` runs `mkqnximage --type=qemu --arch=x86_64 --graphics=no --build`: all options accepted (VERIFY-QNX-02), about 4 s, 173 MB in `build/image`. The programs built beforehand (`pci-probe`, `wdt-bite`, `shm-pingpong`) are added to `/system/bin` through `local/snippets/system_files.custom`, so no NIC or ssh is needed to get files into the guest. mkqnximage warns that root ssh needs an ssh identity (`--ssh-ident=none` silences it); not used.
- **First real `qcc` build (VERIFY-QNX-01).** `pci-probe.c` and `shm-pingpong.c` compiled with `-Wall -Wextra -Werror` on the first try. `wdt-bite.c` failed on one `printf`: on QNX x86_64 `PRIu64` is `lu` and `uint64_t` is `unsigned long`, while an `ull` expression is `unsigned long long`. Fixed with a cast (commit 5db3920). `wdt-bite` and `shm-pingpong` have not run yet.
- **How QNX starts QEMU (VERIFY-QNX-03).** Read from the SDP's `host/common/mkqnximage/qemu/runimage` (the script itself needs a host bridge, which WSL does not have): `-kernel output/ifs.bin`, `-drive file=output/disk-qemu.vmdk,if=ide`, virtio-rng, `-nographic`, `-m` default 1G, `--enable-kvm --cpu host`, a virtio NIC on `-netdev bridge`, and **no `-machine`, so QEMU's default `pc`**. Copied to `scripts/qemu-base.args` with two differences: no bridge NIC, and the PIIX3 IDE controller below.
- **q35 needs an IDE controller (VERIFY-QNX-04).** With the unchanged `if=ide` drive, q35 gives the guest an AHCI disk. The guest boots, then logs `xpt_configure: No eide interfaces found`, `Unable to access /dev/hd0`, cannot mount `/system` and gives up: the image mounts its disks with `devb-eide`. Adding `-device piix3-ide` and attaching the disk to it with `ide-hd` fixes it (`Intel 82371SB`, `QEMU HARDDISK`, file systems mounted, `Startup complete`). **q35 is kept**; the cost is one more PCI device, unrelated to TETHER, in the VM. Not tried: the `pc` machine, or `devb-ahci` (needs a changed image). **Approved by Maher on 2026-12-02** (relayed by the "Tether plan review" session): q35 plus the added PIIX3 IDE controller stays the boot setup (VERIFY-QNX-04).
- **Boot.** Guest `uname -a`: `QNX noname 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64` ("8.0.0" is the OS release string; the build date is the 8.0.6 kernel's). `Startup complete` after 20.4 s and 20.7 s (two boots, QEMU/KVM nested in WSL2; one-off numbers, not a benchmark). The image starts a root shell on the serial console (`/dev/ser1`, no login), which `./tether run` shows in the terminal (`Ctrl-A x` quits QEMU).
- **Exit check (plan, Nov 23–25 row): PASS.** `pci-tool -v` lists `8086/25ab` ("6300ESB Watchdog Timer", B0:D5:F0) and `1af4/1110` ("QEMU Inter-VM shared memory device", B0:D6:F0). `pci-probe -d` finds 2 of 2: the i6300esb reads `CONFIG 0x60 = 0x0000` and `LOCK 0x68 = 0x00`, BAR0 at `0xfebd6000` (16 bytes); the ivshmem has BAR0 at `0xfebd7000` (256 bytes) and BAR2 at `0xfe000000` (4 MiB); neither shows an MSI, MSI-X or PCIe capability (plain mode, as QEMU-IVSHMEM-04 says). The 64 bytes read from BAR2 start with the `TETHER-HELLO-<time>` marker the host wrote into the shared-memory file before boot.
  - **VERIFY-QNX-06 closed:** `mmap_device_memory()` on the BAR2 address from `pci_device_read_ba()` works.
  - `pci_device_read_irq()` printed `IRQ[0] = 0` for both devices. What that means was not investigated; it matters only for the doorbell test (c).
  - Other devices the guest lists: PIIX3 IDE, QEMU's default 82574L NIC (unused: the image drives virtio-net only), a VGA, a virtio RNG, and the ICH9 LPC, AHCI and SMBus.

**ENV-06 (2026-12-02, measured; follow-up 2026-12-03): QEMU's i6300esb model only accepts exact-width config writes; this path widened them.** In this QEMU guest, `pci_device_cfg_wr8/16/32` (`<pci/pci.h>`, `libpci`, SDP 8.0.6) all reach the device as 4-byte config writes, so the i6300esb's CONFIG and LOCK are written through the device's own ECAM page with the exact width. Found while running kill test (a) (`docs/gates/2026-11-28.md`).

- **Symptom.** The first (a) run armed the watchdog and saw no bite in 40 s, no QMP event and no reset. Killing the armed process and reading config space back gave `CONFIG 0x0007` and `LOCK 0x02`.
- **Why that is wrong.** QEMU 8.2.2's `i6300esb_config_write` handles `0x60` only when `len == 2` and `0x68` only when `len == 1`, and those branches store nothing. Any other width goes to `pci_default_write_config`, which does store. A read-back of `0x0007`/`0x02` therefore means the write took the generic path: scale, reboot bit and enable never reached the model, so its timer never started (QEMU-WDT-03, -04).
- **Measured.** QEMU's `-trace memory_region_ops_write` on the same run (guest B0:D5:F0, ECAM base `0xb0000000` from the q35 PCIEXBAR): `addr 0xb0028060 value 0x7 size 4` and `addr 0xb0028068 value 0x2 size 4`. QNX reaches config space through ECAM and `pci_device_cfg_wr16`/`wr8` become **4-byte** writes. The watchdog's MMIO writes were already right: `0x80`, `0x86` as size 2 to `0x0c`; preloads `0x7f282` (520834) as size 4 to `0x00` and `0x04`.
- **Fix.** `tools/killtest/pcimap.c` `pcimap_map_cfg()`: read PCIEXBAR from the host bridge (8086:29c0, offset `0x60`; `pci_device_cfg_rd32` works there), compute `base + (bus<<20 | dev<<15 | fn<<12)`, `mmap_device_memory()` that 4 KB page, check vendor/device id in it, and issue `uint16_t`/`uint8_t` stores. Reads still go through the PCI server (reads are not width-sensitive in the model). With this, (a) passes (two runs).
- **DECISION (driver):** `wdt-i6300esb` must write CONFIG and LOCK through the device's own ECAM page, not through `pci_device_cfg_wr8/16`. Open: how the real driver should find the ECAM base (PCIEXBAR works on q35 only; the PCI server's own configuration or the ACPI MCFG table would be general). Because QNX's server also accesses ECAM, only the device's own page is touched, so there is no shared index register to race on.
- **Consequence for tests.** The model never stores what its CONFIG/LOCK handlers accept, so reading `0x60`/`0x68` returns the reset values (`0x0000`/`0x00`) whatever was armed: use QMP events and timing, not config read-back, as evidence. `run_a.py` checks that the QMP watcher connected, so an empty event list cannot hide a dead watcher.
- **Follow-up (2026-12-03, `results/env06-cfg-width.json`, `tools/killtest/run_cfg_width.py`).**
  - **The calls.** The first try of (a) used `pci_device_cfg_wr16(hdl, 0x60, …, NULL)` and `pci_device_cfg_wr8(hdl, 0x68, …, NULL)` from `<pci/pci.h>`, `libpci.so.3.0` (`-lpci`).
  - **Widths under QEMU's trace.** `pci_device_cfg_wr8/16/32` → 4/4/4 bytes; direct stores to the device's ECAM page → 1/2/4 bytes.
  - **The search for a correct-width API.** `libpci` exports only `pci_device_cfg_wr8/16/32/64` for config writes. The one candidate, `_pci_device_cfg_wr8/16/32` (`<pci/hw_cfgspace.h>`, `libpci_hw_common`), is meant for PCI server hardware modules: linking it into a program fails on unresolved `hw_*` symbols that no SDP library provides, so it was never run.
  - **Conclusion.** No exact-width config-write call usable from a driver process was found, and the ECAM decision stands. Wording rule (CODELAB-01): never call this a QNX PCI server bug.
- **Not known:** whether other QNX 8.0.6 hardware setups (real chipsets) behave the same. This is the guest's view of this QEMU model only.

---

## QEMU-WDT: Intel 6300ESB watchdog model

| ID | Fact | Source | Status |
|---|---|---|---|
| QEMU-WDT-01 | PCI IDs: vendor `0x8086` (`PCI_VENDOR_ID_INTEL`), device `0x25ab` (`PCI_DEVICE_ID_INTEL_ESB_9`), class `PCI_CLASS_SYSTEM_OTHER` | `wdt_i6300esb.c:469-471`; `include/hw/pci/pci_ids.h:245,251` | VERIFIED |
| QEMU-WDT-02 | BAR0 is a 16-byte MMIO region; there are no other BARs | `wdt_i6300esb.c:448-450` | VERIFIED |
| QEMU-WDT-03 | Config register `0x60` (CONFIG) is handled **only for 16-bit accesses**. Bit 5 set = reboot **disabled**; bit 2 set = 1 MHz scale (clear = 1 kHz); bits 0–1 = stage-1 interrupt type (0 IRQ, 2 SMI, 3 disabled). Other widths fall through to generic config space. **Seen in the guest (ENV-06): QNX's `pci_device_cfg_wr16` arrives as a 4-byte write, so it falls through; the handler stores nothing, so `0x60` always reads back the reset value.** | `wdt_i6300esb.c:41,56-58,219-223,247-252` | VERIFIED |
| QEMU-WDT-04 | Config register `0x68` (LOCK) is handled **only for 8-bit accesses**. Bit 0 = lock (nowayout), bit 1 = enable, bit 2 = free-run. Once locked, further LOCK writes are ignored until device reset. Enable 0→1 starts stage 1; clearing enable stops the timer. **Seen in the guest (ENV-06): QNX's `pci_device_cfg_wr8` arrives as a 4-byte write, so enable never took effect; it needs a real 1-byte write. The handler stores nothing, so `0x68` always reads back `0x00`.** | `wdt_i6300esb.c:42,51-53,224-234` | VERIFIED |
| QEMU-WDT-05 | MMIO: `0x00` timer1 preload, `0x04` timer2 preload, `0x08` GINTSR, `0x0c` reload. | `wdt_i6300esb.c:45-48` | VERIFIED |
| QEMU-WDT-06 | **Unlock:** write `0x80` then `0x86` to `0x0c` (any width). The next **16- or 32-bit** write that is not part of the unlock sequence is accepted and consumes the unlock, whatever it does. 8-bit writes only take part in the unlock sequence and never consume it. | `wdt_i6300esb.c:296-306` (writeb), `314-317,336` (writew), `347-350,358` (writel) | VERIFIED |
| QEMU-WDT-07 | **Access widths (not in the plan):** after unlock, **kick (`0x100`) and boot-flag clear (`0x200`) only work as 16-bit writes to `0x0c`**. **Preloads only work as 32-bit writes to `0x00`/`0x04`**. A write of the wrong width still consumes the unlock but does nothing. Preloads are masked to 20 bits. | `wdt_i6300esb.c:319-337` (writew), `352-358` (writel) | VERIFIED |
| QEMU-WDT-08 | **Boot cause (not in the plan):** `0x1200` is returned **only by a 16-bit read of `0x0c`**. 32-bit and 8-bit reads always return 0. Writing `0x200` or `0x1000` (16-bit, after unlock) clears it. The flag survives the VM reset because device reset does not touch it. | `wdt_i6300esb.c:157,264-294,331-333` | VERIFIED |
| QEMU-WDT-09 | Stage-1 interrupt is **not implemented**: QEMU only prints `i6300esb_timer_expired: I would send APIC 1 INT 10 here...` (IRQ type) or an SMI line to **its own stderr**, then starts stage 2. With type 3 (disabled) nothing is printed. | `wdt_i6300esb.c:184-196` | VERIFIED |
| QEMU-WDT-10 | Stage-2 expiry with reboot enabled: sets the previous-reboot flag, calls `watchdog_perform_action()`, then resets the device. In free-run mode stage 1 restarts. | `wdt_i6300esb.c:197-208` | VERIFIED |
| QEMU-WDT-11 | Timeout per stage, in ns: `preload << 15` (1 kHz) or `preload << 5` (1 MHz), times 30. So 1 MHz: 0.96 µs per count, max ≈ 1.007 s per stage. 1 kHz: ≈ 0.983 ms per count, max ≈ 1031 s per stage. A bite takes stage 1 + stage 2. | `wdt_i6300esb.c:121-133` | VERIFIED |
| QEMU-WDT-12 | A kick restarts **stage 1**, even during stage 2. | `wdt_i6300esb.c:321-325` | VERIFIED |
| QEMU-WDT-13 | The timer runs on `QEMU_CLOCK_VIRTUAL`: it advances while the VM runs and stops while the VM is paused (for example `stop` in QMP). A stall *inside* the guest does not stop it, which is what tier 3 needs. | `wdt_i6300esb.c:137,445` | VERIFIED |
| QEMU-WDT-14 | Reset defaults: reboot enabled, 1 kHz scale, IRQ type, not locked, not enabled, both preloads `0xfffff`. | `wdt_i6300esb.c:159-168` | VERIFIED |
| QEMU-WDT-15 | **v8.2.2 difference:** `ESB_WDT_INTTYPE` is `0x11` instead of `0x03`, so on v8.2.2 the stored interrupt type is `data & 0x11`. Writing type 3 stores 1 (prints nothing either way). Fixed in later versions. Everything else in the device logic is the same in master, v11.1.3 and v8.2.2. | `v8.2.2:wdt_i6300esb.c:58` vs master `:58`; diff of the three files | VERIFIED |

## QEMU-ACT: watchdog action and QMP event

| ID | Fact | Source | Status |
|---|---|---|---|
| QEMU-ACT-01 | Every watchdog action first sends the QMP `WATCHDOG` event with `data.action`, then acts. For `reset`: event, then `qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET)`. | `hw/watchdog/watchdog.c:45-90` (reset at `:51-52`); same order in v8.2.2 | VERIFIED |
| QEMU-ACT-02 | The default action is `reset`. | `hw/watchdog/watchdog.c:35` | VERIFIED |
| QEMU-ACT-03 | Event schema: `{ 'event': 'WATCHDOG', 'data': { 'action': 'WatchdogAction' } }`; actions: reset, shutdown, poweroff, pause, debug, none, inject-nmi. | `qapi/run-state.json:285-286,313-315` | VERIFIED |
| QEMU-ACT-04 | Both `-action watchdog=reset` and `-watchdog-action reset` exist on master. **DECISION:** use `-action watchdog=reset`. | `qemu-options.hx:5272,5411` | VERIFIED |

## QEMU-IVSHMEM: shared-memory device

| ID | Fact | Source | Status |
|---|---|---|---|
| QEMU-IVSHMEM-01 | PCI IDs: vendor `0x1af4` (`PCI_VENDOR_ID_REDHAT_QUMRANET`), device `0x1110`. | `ivshmem-pci.c:43-44,1014-1015`; `include/hw/pci/pci.h:80` | VERIFIED |
| QEMU-IVSHMEM-02 | BAR0: 256-byte MMIO registers. `0x00` INTRMASK, `0x04` INTRSTATUS, `0x08` IVPOSITION (read-only, VM id), `0x0c` DOORBELL. | `ivshmem-pci.c:50,124-127,223-232,871` | VERIFIED |
| QEMU-IVSHMEM-03 | BAR2 = shared memory, registered as **64-bit prefetchable** memory. The QNX side must handle a 64-bit BAR. | `ivshmem-pci.c:929-933` | VERIFIED |
| QEMU-IVSHMEM-04 | BAR1 = MSI-X table and PBA, only on `ivshmem-doorbell` (`msix_init_exclusive_bar(..., 1, ...)`). | `ivshmem-pci.c:751-756`; spec `docs/specs/ivshmem-spec.rst:31-33` | VERIFIED |
| QEMU-IVSHMEM-05 | `ivshmem-doorbell` **always** sets the MSI feature in its instance init. Its properties are `chardev`, `vectors` (default 1), `ioeventfd`, `master`. There is no `msi=off`. | `ivshmem-pci.c:1103-1116` | VERIFIED |
| QEMU-IVSHMEM-06 | With the MSI feature, a peer interrupt is delivered **only if the guest has enabled MSI-X**; otherwise it is silently dropped (no INTx fallback). INTx via INTRSTATUS is used only by devices without the MSI feature. | `ivshmem-pci.c:253-273` (`:267` msix_enabled check, `:271` INTx path) | VERIFIED |
| QEMU-IVSHMEM-07 | Doorbell write: high 16 bits = destination peer id; the code uses only the **low 8 bits** as the vector (`val & 0xff`), although the spec says low 16 bits. | `ivshmem-pci.c:177-178`; spec `:99-101` | VERIFIED |
| QEMU-IVSHMEM-08 | ioeventfd requires MSI (realize fails otherwise). | `ivshmem-pci.c:857-862` | VERIFIED |
| QEMU-IVSHMEM-09 | The ivshmem spec is identical in master and v8.2.2; the device code differs only in error handling and renamed internals. | diff of the three versions | VERIFIED |

---

## QNX-DOC: QNX SDP 8.0 documentation (read 2026-11-24)

Pages fetched from `https://www.qnx.com/developers/docs/8.0/` and read directly. Documentation is
not a compile: each item still closes for good only when `qcc` accepts it on the Linux host (Ubuntu under WSL2, ENV-02).

| ID | Fact | Source page | Status |
|---|---|---|---|
| QNX-DOC-01 | `pci_device_cfg_wr8/16/32/64(pci_devhdl_t hdl, uint_t offset, uintN_t val, uintN_t *val_p)`: takes the **attach handle**, plus `val_p` = NULL or where to store the register's read-back value. Writes need a successful attach. | `com.qnx.doc.pci_server/topic/pci_device_cfg_wr.html` | VERIFIED (docs) |
| QNX-DOC-02 | `pci_device_cfg_rd*()` and `_wr*()` only reach **device-specific** config space, offsets `0x40`–`0xFF` (PCI) or `0x40`–`0xFFF` (PCIe); lower offsets fail with `PCI_ERR_EINVAL`. The i6300esb registers `0x60`/`0x68` are in range. | `pci_device_cfg_rd.html`, `pci_device_cfg_wr.html` | VERIFIED (docs) |
| QNX-DOC-03 | `pci_attachFlags_DEFAULT = pci_attachFlags_OWNER = (pci_attachFlags_e_SHARED \| pci_attachFlags_e_OWNER)`; `pci_attachFlags_EXCLUSIVE_OWNER` also exists. | `pci_device_attach.html` | VERIFIED (docs) |
| QNX-DOC-04 | `int_t pci_device_find_capid(pci_bdf_t bdf, pci_capid_t capid)` returns the capability index, or -1 if absent. | `pci_device_find_capid.html` | VERIFIED (docs) |
| QNX-DOC-05 | `ClockPeriod()`: the `new` argument "is not used", so the clock period **cannot be changed at runtime** in 8.0. | `com.qnx.doc.neutrino.lib_ref/topic/c/clockperiod.html` | VERIFIED (docs) |
| QNX-DOC-06 | HAM heartbeats: `ham_attach_self(name, hp, hpdl, hpdh, flags)` takes `hp` = heartbeat interval in **nanoseconds**, `hpdl`/`hpdh` = missed beats before `CONDHBEATMISSEDLOW`/`HIGH`; 0 = no heartbeat; the client must still call `ham_heartbeat()`. **`HAMHBEATMIN` = 1000000000UL ("minimum hb interval (1000 msec)")**, so HAM cannot check faster than once a second. HAM counts beats per interval, so a missed beat is seen at the next interval mark. Also in the header: `CONDRAISE`/`ham_entity_condition_raise()` and `ham_action_execute()`. | `com.qnx.doc.ham/topic/hamapi/ham_attach_self.html`; SDP 8.0.6 `target/qnx/usr/include/ha/ham.h` lines 50, 71, 85–93, 107–131 (read 2026-12-04) | VERIFIED (docs + header) |

**Leads, not yet checked by us:** Gemini (Antigravity, `gemini-4-carbon-high`, web search only) researched
every VERIFY-QNX item on 2026-11-24; its report, with a URL per claim, is in
`docs/research/qnx80-api-gemini.md`. The five rows above are the ones we confirmed on the pages
themselves. Two of its claims matter soon and are **unconfirmed** (the page returned 404 for us):
- the default tick is 1 ms (`clock_freq:1000`), changed only with `procnto -C` in the buildfile, with
  sub-tick timers via `TIMER_TOLERANCE` (needs `PROCMGR_AID_HIGH_RESOLUTION_TIMER`);
- QNX's documented QEMU command for this image uses the **default `pc` machine** (not q35), an
  `if=ide` disk and `-netdev bridge,br=virbr0`. If true, q35 may not find the boot disk, and bridge
  networking needs host setup (see VERIFY-QNX-03, -04).

## VERIFY: open items (do not build on these until checked)

| ID | Item | How to check | Needed by |
|---|---|---|---|
| VERIFY-QEMU-INSTALLED | Installed QEMU version matches the behaviour above. **Version part DONE 2026-11-24:** installed QEMU is 8.2.2 (`1:8.2.2+ds-0ubuntu1.18`), the v8.2.2 row that the QEMU-* facts already cover (QEMU-WDT-15 is its one difference). `info pci` on the installed binary shows the BARs of QEMU-WDT-02, QEMU-IVSHMEM-03 and -04. The Ubuntu changelog mentions the i6300esb only for an old CVE patch (`watchdog-6300esb-add-exit-function-CVE-2016-10155`, already upstream) and has no ivshmem device patch. Not compared line by line: the Ubuntu-patched source was not fetched. **Behaviour check: DONE 2026-12-02 for the i6300esb** by kill test (a): the installed binary bites about 1.0 s after a 500 ms + 500 ms arming, emits QMP `WATCHDOG` with `action: reset`, resets, and returns `0x1200` from a 16-bit read of `0x0c` afterwards (QEMU-WDT-03, -04, -06, -07, -08 held; the one surprise was on the guest side, ENV-06). **ivshmem behaviour, DONE 2026-12-02 by kill test (b) (data path only):** with `ivshmem-plain` the installed binary shares the file both ways (the guest read 38,098 and 55,647 distinct host frames, the host read 38,134 and 55,679 distinct guest answers in two 60 s runs); the rate and timing thresholds of (b) failed (gate file). | `qemu-system-x86_64 --version`; diff its `wdt_i6300esb.c` and `ivshmem*.c` against this table | Nov 25 (version); Nov 28 (behaviour) |
| VERIFY-QNX-01 | **DONE 2026-12-02 for `tools/probe/pci-probe.c` and the kill-test programs (ENV-05):** every name below compiled with `-Wall -Wextra -Werror` against the real SDP headers, and `pci-probe` ran in the guest. **Behaviour caveat (ENV-06): `pci_device_cfg_wr8/16` reach the device as 32-bit writes; use ECAM for width-sensitive writes.** (Docs had agreed for every name except where QNX-DOC-01/02 forced a fix.) QNX 8.0 names and signatures used by `tools/probe/pci-probe.c`. PCI: `<pci/pci.h>`, `pci_device_find`, `pci_device_attach`, `pci_attachFlags_DEFAULT`, `pci_device_read_ba`, `pci_reqType_e_UNSPECIFIED`, `pci_ba_t` fields (`addr`, `size`, `type`, `attr`, `bar_num`), `pci_device_read_irq`, `pci_device_cfg_rd8/16` (taking a `pci_bdf_t`), `pci_device_detach`, `pci_strerror`, `PCI_ERR_OK`, `PCI_BDF_NONE`, `PCI_CCODE_ANY`, `PCI_BUS/DEV/FUNC`, types `pci_vid_t`, `pci_did_t`, `pci_irq_t`, `int_t`, library `-lpci`. Memory: `mmap_device_memory`, `munmap_device_memory`, `PROT_NOCACHE`. (2026-11-23: the file compiles with `-Wall -Wextra -Werror` against a hand-written **mock** of these names on the Windows box. That proves only that the C is self-consistent, not that the names are right.) | Compile against the SDP headers; read `<pci/pci.h>` and the 8.0 PCI server docs | Nov 25 |
| VERIFY-QNX-02 | **DONE 2026-12-02 (ENV-05):** all four options are accepted; it produces `output/ifs.bin`, `output/disk-qemu` and `disk-qemu.vmdk`. `mkqnximage` options used by `scripts/build-image.sh` (`--type`, `--arch`, `--graphics`, `--build`) and what files it produces for QEMU | `mkqnximage --help`; the script refuses to run if an option is missing | Nov 25 |
| VERIFY-QNX-03 | **DONE 2026-12-02 (ENV-05):** read from `runimage`, now `scripts/qemu-base.args`. The QEMU command line mkqnximage uses to boot its image (kernel/IFS, disk, NIC model, machine type) | Run the image once with mkqnximage and copy its command into `build/image/qemu-base.args` | Nov 25 |
| VERIFY-QNX-04 | **Boots on q35 only with a PIIX3 IDE controller added, and enumerates PCI (ENV-05); approved by Maher 2026-12-02.** QNX 8.0 boots and enumerates PCI on `-machine q35`. Risk: QNX's own QEMU command may use the `pc` machine with an IDE disk (QNX-DOC leads); if q35 cannot find the disk, compare with `pc` and ask Maher before switching | Boot; run `pci-tool -v` and `tools/probe/pci-probe` | Nov 25 |
| VERIFY-QNX-05 | `qcc` target name for x86_64 on SDP 8.0. **DONE 2026-12-01:** `-Vgcc_ntox86_64` is correct (compiler 12.2.0, default target; ENV-04) | `qcc -V` | Nov 25 |
| VERIFY-QNX-06 | **DONE 2026-12-02 (ENV-05):** works; the guest read the host's marker from BAR2. `mmap_device_memory()` on a 64-bit prefetchable BAR address returned by `pci_device_read_ba()` | `pci-probe -d` on BAR2 | Nov 25 |
| VERIFY-QNX-07 | **Tick measured 2026-12-02: 1 ms** (`tools/killtest/clock-tick`: `ClockPeriod()` 1,000,000 ns, `clock_getres(CLOCK_MONOTONIC)` 1,000,000 ns), the same as the 1 kHz loop period. Wake-up lateness measured in (b): p50 ≤ 0.97 ms and p99 ≤ 1.41 ms at default priority, p50 ≤ 0.43 ms and p99 ≤ 0.86 ms at SCHED_FIFO 50 (gate file). Clock period and timer options for a 1 kHz loop. `ClockPeriod()` cannot change it (QNX-DOC-05); `procnto -C` and `TIMER_TOLERANCE` are leads **not tried** (an image change is Maher's call) | `clock-tick` in the guest; the kill-test (b) wake-up numbers | Nov 28 (done Dec 2) |
| VERIFY-QNX-08 | Enabling MSI-X with `pci_device_cfg_cap_enable()` and vector numbering | 8.0 PCI server MSI docs | Nov 28 (c) |
| VERIFY-QNX-09 | `SCHED_SPORADIC` parameter names. **Names DONE 2026-12-04:** `apps/flightctl/flightctl_qnx.c` compiles with `qcc -Vgcc_ntox86_64 -Wall -Wextra -Werror` against the SDP 8.0.6 headers using `sched_priority`, `sched_ss_low_priority`, `sched_ss_max_repl`, `sched_ss_repl_period`, `sched_ss_init_budget` and `sched_curpriority`. Behaviour stays open until it runs in the guest | 8.0 docs | Dec 1 |
| VERIFY-QNX-10 | HAM API names (`ham_attach`, `ham_condition`, `ham_action_restart`, `ham_heartbeat`, ...). **Names DONE 2026-12-02:** all four are declared in `ha/ham.h` (the HAM add-on had to be installed first, ENV-04). Signatures and behaviour stay open until the code that uses them compiles and runs. **2026-12-04:** `ham_attach_self`, `ham_heartbeat` and `ham_detach_self` compile and link (`-lham`) in `flightctl`; the 1 s minimum interval is QNX-DOC-06 | 8.0 HAM docs; compile the HAM code | Dec 4 |
| VERIFY-QNX-11 | `procmgr_ability()` ability names for dropping privileges. **Names DONE 2026-12-04** (same `flightctl` compile): `PROCMGR_ADN_ROOT`, `PROCMGR_ADN_NONROOT`, `PROCMGR_AOP_DENY`, `PROCMGR_AOP_LOCK`, `PROCMGR_AID_IO`, `_MEM_PHYS`, `_INTERRUPT`, `_SPAWN`, `_SETUID`, `_SETGID`, `_PRIORITY`, `_PATHSPACE`, `PROCMGR_AID_EOL`. Whether the deny+lock call succeeds after `setuid()`, and what it blocks, stays open until it runs in the guest | 8.0 docs | Dec 8 |
| VERIFY-QNX-12 | Simplest correct way to hand BAR2 to clients (shared-memory object vs read/write) | 8.0 docs | Nov 28 |

## SIM: host plant and hover controller (2026-11-24)

- **DECISION (own model):** `host/sim/quad.xml` is our own MJCF quadrotor, not a third-party model: no meshes, no licence questions, every parameter known. 1.000 kg, X layout, arm 0.12 m, 4 rotors at f_max 6 N each, 20 ms first-order motor lag (MuJoCo `filter` actuator dynamics), yaw torque coefficient 0.016 m with signs (-, +, -, +). Explicit `<inertial>` keeps the inertial frame aligned with the body frame. The plan's "use a ready model if available" was traded for this.
- **DECISION (controller):** `apps/flightctl/hover_ctl.c` is portable C11 (no heap, no I/O, no hidden state), so QNX `flightctl` can reuse it unchanged. Position PID in the world frame, geometric attitude PD on SO(3), closed-form mixer. Gains: kp 4, kd 3.6, ki **0.15** (Gemini lowered it from 0.5 to keep takeoff error under 5 cm at 6 s), attitude 15 rad/s roll/pitch and 6 rad/s yaw, damping 0.9, tilt limit 30 deg.
- **Result (MuJoCo sim on the Windows host, controller at 1 kHz, 2026-11-24):** takeoff to 1 m error 2.9 cm at 6 s; step to (1, -0.5, 1.5) error 3.4 cm at 8 s, max tilt 18.1 deg; 2 N push for 0.2 s: peak error 10.1 cm, back to 0.3 cm 3 s later, max tilt 7.3 deg; 90 deg yaw: 0.0 deg error at 5 s. The plan's Dec 2 risk "quadrotor hover unstable" is retired for the plant; it reopens only if the QNX loop timing degrades it.
- **Test strength:** a deliberately broken drone (yaw signs flipped in the model only) ends 159 deg off target, against a 5 deg test limit, so the yaw test detects sign errors. `plant.params()` also refuses a model with wrong yaw signs.
- **Provenance:** model, plant, controller and tests were written by Gemini (Antigravity, `gemini-4-carbon-high`) from Claude's spec; Claude compiled them with `-Wall -Wextra -Werror -Wconversion`, ran the tests and the mutation check.

## BRIDGE: field meanings and the host ESC (2026-11-24)

No layout change; ABI version stays 1.

- **DECISION (BRIDGE-01, heartbeat):** `cmd.heartbeat` = the frame number (`host_seq / 2`) of the state the guest used to compute that command, as the kill-test ping-pong already does. The host derives the command age in frames (current frame minus heartbeat). A guest that is alive but stuck on an old frame shows up as a growing age.
- **DECISION (BRIDGE-02, safe-state flag):** `hdr.flags` bit 0 (`safe_state_req`) is written only by the guest and means "guest asks the host for safe state". The host only reads it. The host writes the header only on a fresh buffer (bad magic or version), never under a running guest, so it can't reset the sequence counters.
- **DECISION (BRIDGE-03, fresh command):** a command is fresh when `read_cmd()` returns a `guest_seq` different from the last one the host accepted. A command is valid when all four motors are finite and within [0, 1]. Invalid commands are never applied.
- **DECISION (ESC-01, host ESC policy):** the host ESC model holds the last valid command while the guest is silent (plan B9: tiers 1 and 2 recover in ms). It enters safe state on a QMP `WATCHDOG` event (tier 3) or on the guest's `safe_state_req` (tier 2). In safe state an independent host controller levels the drone, descends at 0.4 m/s and disarms after touchdown. Control returns to the guest only after landing, and only after 200 consecutive fresh valid commands (200 ms at 1 kHz). Three edge rules, added after review:
  - A trigger while DISARMED or LANDED is logged and ignored, because motors off is already the safe state.
  - Safe state entered while the drone is still on the floor outputs zero motors at once and never lifts off.
  - Floor contact with tilt above 60 deg counts as a crash: motors go to zero immediately and stay there.
- **Result (FTTI-01, MuJoCo sim on host, alt 1.0 m, 10 ms sweep):**
  - cut_all: FTTI 0.31 s.
  - motor0_dead (command fault): FTTI 0.14 s.
  - hold_last: FTTI ≥ 2.0 s (the sweep limit), with or without a 1 N wind. Under a 1 N wind the hazard is drift (0.5 m at 1.0 s), not a crash.
  - Consequence for the ESC-01 hold policy: a whole-system stall leaves the motors at the last command, so the watchdog's detect-and-react time is budgeted against hold_last, while cut_all (0.31 s) is the bound if the ESC ever loses its command entirely.
  - The detection side gets measured in QEMU (C2); the safety one-pager (C4) does the comparison.
  - Details: `tools/ftti/README.md`, `results/ftti-sim-*.json`.
- **Provenance and test strength:** `esc.py`, `safe_descent.py`, `sim_bridge.py`, `fake_flightctl.py`, `tools/ftti/` and their tests were written by Gemini (`gemini-4-carbon-high`) from Claude's spec, in two rounds, the second fixing six review findings. Claude ran all 38 Python host tests and the 65 C checks, plus 15 deliberate mutations (wrong arming count, accepting NaN, ignoring the QMP event, a too-fast descent, never disarming, no crash cutoff, ignoring wind, ...); all 15 were caught. A 20 s realtime run with the separate-process guest did stall → fake-wdt at +300 ms → touchdown at 0.14 m/s → re-arm 200 ms after resume → back at 1.03 m.
- **DECISION (BRIDGE-04, event ring, 2026-12-03):** no layout change. `evring.head` (written by the guest) and `evring.tail` (written by the host) are free-running `uint32_t` **byte** counters. Used bytes = `head - tail` (mod 2^32), never more than `TETHER_EVRING_SIZE`; logical byte k sits at `buf[k % TETHER_EVRING_SIZE]`.
  - A record is one line of text (1 to 511 bytes, no newline) plus `'\n'`.
  - Guest: reads `tail` with acquire, copies the whole record (wrapping at the end of `buf`), then stores the new `head` with release. Without room for the whole record it writes nothing and counts a drop (`evring_drops`), so a record is never half-written.
  - Host: reads `head` with acquire, consumes up to it, then stores `tail`.
  - After a driver restart or a VM reset the guest continues from the existing `head`, so events written before a watchdog bite are still read by the host. If `head - tail` is out of range (corrupt), the guest sets `head = tail` and counts `evring_resets`.
  - **Host reader (2026-12-04; specified by Claude, written by Gemini, reviewed by Claude):** `abi.Bridge.read_events()` consumes whole records up to the last `'
'`. It never writes `head` or `buf`, and leaves bytes after the last `'
'` in the ring. A corrupt ring (`head - tail > TETHER_EVRING_SIZE`, or a full ring with no `'
'`) is resynced with `tail = head`, logged as `EVRING_RESYNC` and counted. `abi.Bridge.write_event()` is the Python mirror of the guest producer, for tests and the fake guest.
  - `sim_bridge` drains the ring on every physics step into the JSONL log. Fields follow CLOCK-01: `t_mono_ns` is the host read time, `t_guest_ns` is the guest's own stamp, and `t_guest_host_ns` is the guest stamp converted through `sync.guest_mono_ns`, only within 1 s of the sync sample (so never across a reboot) and accurate to about the 1 ms sync period. The host always sets `via: "evring"` and `sim_time_ns`. A line that isn't a JSON object becomes `GUEST_TEXT`. The dashboard shows the last 20 guest events.

- **DECISION (ESC-03, guest command rate below the physics rate, 2026-12-04):** for QNX runs `sim_bridge --publish-every 2` publishes a frame every 2nd 1 ms physics step (500 Hz, GATE-01). The physics, ESC, QMP and fake watchdog still run every step, and the host never waits for the guest. Found while writing the spec: the ESC reset its arming count on every step without a new command, so at 500 Hz the drone would never have armed under QNX. The ESC now takes a command period (`cmd_period_ns`, 2 ms at 500 Hz) and an arming gap (`arm_gap_ns`):
  - Arming (50 commands) and re-arming (200 commands) still count commands, so they take 100 ms and 400 ms at 500 Hz. The count restarts on an invalid command, on `safe_state_req`, or after more than `arm_gap_ns` without a fresh valid command.
  - The default gap is 1.5 command periods, which reproduces the 1 kHz behaviour exactly (every existing test passes unchanged). At `--publish-every 2` the command-line default is 3 periods (6 ms), because DEVP-01 measured answer gaps up to 4.7 ms in normal running.
  - `missed_frames` now counts host steps on which the guest's command was overdue (stale for at least one command period).
  - Negative controls: 32 of 33 deliberate breakages of the new host code are caught. The one left (not clearing the last arming time on a mode change) can't change behaviour, because the count is already 0 after every transition.
- **DECISION (ESC-02, fake watchdog):** for runs without QEMU (the Windows box, tests), `sim_bridge --fake-wdt-ms N` emulates the i6300esb on the host. It is logged as `src: "fake-wdt"`, and its numbers are never reported as watchdog measurements.

## DASH: host dashboard (2026-11-24)

- **DECISION (DASH-01, separate read-only process):** `host/dashboard/dashboard.py` runs as its own process, so it never takes the GIL from the 1 kHz loop. It works unchanged when the guest is real QNX, because `sim_bridge` stays on the host either way.
  - It maps the shared memory read-only (`mmap.ACCESS_READ`, its own struct-based seqlock reader) and follows the JSONL event log. It never writes to either.
  - It binds to 127.0.0.1 only; another address needs `--allow-remote`.
  - Stdlib server, plain HTML/CSS/JS, no CDN or external fonts.
- **DECISION (DASH-02, STATS events):** `sim_bridge` writes a `STATS` event every 100 ms of sim time with:
  - the ESC counters;
  - the motors actually applied;
  - the safe-descent phase;
  - a cumulative 11-bin histogram of guest command inter-arrival (from `cmd.guest_mono_ns`, so in guest time).
  - Command-age percentiles come from a fixed-size histogram, not a growing list.
- **DECISION (DASH-03, detection latency):** shown as trigger sim time minus the sim time of the last fresh valid command before it. With the fake watchdog this equals the configured timeout by construction (300 ms), so it only becomes a measurement with the real i6300esb and QMP.
- **Checked:**
  - 7 of 7 deliberate mutations in `dashboard.py` caught: accepting an odd seqlock, a writable mapping, no truncation handling, emitting partial lines, serving files outside the whitelist, binding remotely, a wrong latency.
  - In a browser at exactly 1920x1080 the page fits with no scroll during a live stall-and-recover run. The sampler saw 99.1–99.5% of frames on Windows.
  - Written by Gemini from Claude's spec, plus one round of visual fixes. Claude fixed a test helper and lengthened a smoke test that raced under load.

## VIDEO: demo recording (2026-11-24)

- **DECISION (VIDEO-01, no screen recording):** `tools/video/record_demo.py` never captures the screen, so nothing else on the desktop (other windows, notifications, browser bookmarks) can leak into a video, and it works the same on any monitor or DPI.
  - The drone is rendered offscreen with `mujoco.Renderer` from a trajectory `sim_bridge --record-traj` writes during the run. A gradient skybox is added at render time via `MjSpec`; `quad.xml` is unchanged.
  - The dashboard is captured from headless Chrome with a throwaway profile through the DevTools Protocol (`Page.startScreencast`), using a stdlib WebSocket client.
- **DECISION (VIDEO-02, one wall-clock timeline):** all three videos (drone, dashboard, combined) share one `perf_counter_ns` timeline, so they line up frame for frame. `manifest.json` gives each ESC mode change as a video timecode and uses only relative paths.
- **DECISION (VIDEO-03, compact dashboard layout):** `/?layout=compact` serves a 1280x1080 layout for the right pane of `combined.mp4`: scope, last-fault card, 4 counters, and the full honesty label. The default layout is unchanged.
- **Fixed along the way:**
  - The dashboard sampler recorded a failed (contended) command read as motors = 0, which drew a fake drop to zero. It now records null and counts the failures; a test plus a mutation check cover it.
  - Dashboard capture went from about 17 to about 28 unique fps: the SSE push interval was quantised to 58 ms by the Windows 15.6 ms timer.
- **Checked:** a 30 s run produced three 1009-frame, 30 fps 1080p videos. Frames at hover, mid-descent and landed agree between the drone and the dashboard. 6 video tests, including a real Chrome + ffmpeg end-to-end run, pass. Written by Gemini from Claude's spec in two rounds. Claude fixed a duplicate `startScreencast` call, tuned the drone camera from rendered stills, and silenced client-disconnect tracebacks in the dashboard server.

## WDT: the `wdt-i6300esb` driver (2026-12-03)

**WDT-01 (2026-12-03, DECISION; specified by Claude, written by Gemini, reviewed by Claude).** Design rules of the `/dev/wdt0` resource manager (`drivers/wdt-i6300esb/`, README there):
- **Boot cause:** read once at start-up and cached for the driver's lifetime, then the hardware flag is cleared. The flag survives VM resets (QEMU-WDT-08), so leaving it set would report WATCHDOG after a later normal reboot. Every client sees the cached value. Limitation: a driver restarted within the same boot reports NORMAL, so the boot cause is read early (kicker start-up).
- **Own state, not read-back:** the driver tracks armed, scale and timeouts itself, because QEMU does not store what its CONFIG/LOCK handlers accept (ENV-06).
- **Kicks:** the driver never kicks by itself. `WDT_KICK` always reaches the hardware, even when this driver instance thinks it is disarmed, so a restarted driver never causes a bite.
- **Exit:** the driver never disables the watchdog on exit or SIGTERM, so it keeps protecting the system if the driver dies.
- **Access:** devctls that change state need the file open for writing. `/dev/wdt0` is mode 0600 by default, owned by `-u`/`-g` (the kicker's user).
- **Lock bit:** never set (plan B4).
- **Config writes:** exact width through ECAM, using `drivers/common/pcimap.c` (the same code that ran in kill test (a)).
- **Status 2026-12-03:**
  - host tests: 453 checks pass (`test_wdt_core`);
  - negative controls: 10 deliberate breakages of `wdt_core.c`, all caught;
  - `qcc -Vgcc_ntox86_64 -Wall -Wextra -Werror` builds `wdt-i6300esb` and `tools/wdtctl/wdtctl` against SDP 8.0.6;
  - **QEMU run: 11 of 11 steps pass** (`results/wdt-qemu.json`, run by `tools/wdtctl/run_wdt_qemu.py`, pass rules fixed before the run). The bite came 993.9 ms after enabling through the driver, and 1002.0 ms when the driver was killed right after enabling (window 800–1300 ms). After the reboot the boot cause read 0x1200 (WATCHDOG), and a restarted driver read NORMAL. Kicks held the bite off for 5 s. A non-root open of `/dev/wdt0` was refused with EACCES. QEMU/KVM nested in WSL2, one run, comparisons only.

## DEVP: the `devp-ivshmem` driver (2026-12-03)

**DEVP-01 (2026-12-03, DECISION; specified by Claude, written by Gemini, reviewed by Claude).** Design rules of the `/dev/tether0` resource manager (`drivers/devp-ivshmem/`, README there):
- **Polling (GATE-01):** a 1 ms `CLOCK_MONOTONIC` timer pulse (priority `-P`, default 50) reads `hdr.host_seq` in BAR2 and captures a seqlocked snapshot only when a new frame has arrived; frame number = `host_seq / 2`. Every tick also writes `sync.guest_mono_ns`. BAR0 is mapped only to read IVPOSITION for the start log.
- **Copy-through devctls (least privilege):** clients never map BAR2, so `flightctl` needs no physical-memory or I/O privilege.
  - `TETHER_WAIT_FRAME` returns the cached frame, or blocks up to a timeout. Up to 8 clients can wait; they are answered from the tick.
  - `TETHER_PUT_CMD` writes the command block under `guest_seq`. It replaces the plan's `TETHER_RING`: with polling, writing the command is the signal.
  - `TETHER_SET_FLAGS` accepts bit 0 (`safe_state_req`) only.
  - `TETHER_EVENT` appends to the event ring (BRIDGE-04).
  - `TETHER_GET_STATS` returns counters and a frame inter-arrival histogram.
- **Access:** devctls that read need the file open for reading; devctls that write need it open for writing. `/dev/tether0` is mode 0660 by default, owned by `-u`/`-g`.
- **Frame rule:** `TETHER_WAIT_FRAME` returns any cached frame whose number differs from the caller's `last_frame`. The host resets `host_seq` to 0 when the simulator restarts, so with a "newer than" rule a running controller would have waited until the new count passed the old one (about 50 s at 500 Hz) and the watchdog would have bitten. `skipped_since_last` counts the frames missed between two calls.
- **Cleanup:** the unblock handler (client signalled or killed) and the close handler remove waiting clients, so a HAM restart of `flightctl` leaves no stale entry.
- **Shared-memory ownership:** the driver never writes magic, version or `host_seq` (BRIDGE-02). At start it only repairs an odd `guest_seq` left by a crash in the middle of a write. It does not validate commands (BRIDGE-03: the host ESC does).
- **Not the deadline judge:** the driver reports frames and counters; `flightctl` and the kicker measure the time since the last frame themselves (GATE-01).
- **Status 2026-12-03:**
  - host tests: 376 checks pass (`test_bridge_core`);
  - negative controls: 50 deliberate breakages of `bridge_core.c`, all caught. The first review round left 10 uncaught; Gemini then added 11 tests and fixed two findings: the host-restart stall above, and a 512-byte event with no NUL being cut silently to 511 bytes (now rejected with EINVAL);
  - `qcc -Vgcc_ntox86_64 -Wall -Wextra -Werror` builds `devp-ivshmem` and `tools/tetherctl/tetherctl` against SDP 8.0.6;
  - **QEMU run: 11 of 11 steps pass** (`results/devp-qemu.json`, run by `tools/tetherctl/run_devp_qemu.py`, pass rules fixed before the run).
    - 60 s echo through `/dev/tether0` at SCHED_FIFO 50 against the 500 Hz publisher: 0.047% of host frames not answered, 499.8 answers/s, echo p99 2.31 ms (GATE-01 limits: 1%, 495/s, 10 ms). Kill test (b) with the bare data-driven loop gave 498.8/s and p99 2.14 ms, so going through the driver costs little.
    - The publisher ran for 55 s inside the 60 s echo, so both counters cover the same window. With a longer publisher, frames sent after the echo ended would count as missed.
    - Simulator restart during an echo: the host was down for 1027 ms and the longest gap between answers was 1119 ms, so the controller resumed about 0.1 s after the first new frame (the frame-rule fix above).
    - Also passed: the safe-state flag, the event ring across a driver restart, refusal of a non-root open (EACCES), 8 waiters plus EBUSY for a 9th and cleanup after the waiters are killed, a waiting client released 13 ms after the driver dies, and the slog2 lines.
    - QEMU/KVM nested in WSL2, one run, comparisons only.

## FC: the `flightctl` controller (2026-12-04)

**FC-01 (2026-12-04, DECISION; specified by Claude, written by Gemini, reviewed by Claude).** Design rules of `apps/flightctl/` (README there):
- **Split:** everything that is not a QNX call is in `flightctl_core.c` and host-tested (state conversion, dt, CPU window, stale episodes, event formatting, SEU block, fault-message validation); `flightctl_qnx.c` is the QNX program. The controller math is the same `hover_ctl.c` the simulator already flies, with the plant constants checked against `QuadPlant().params()` by `host/sim/test_flightctl_params.py`.
- **Loop:** waits on `TETHER_WAIT_FRAME` (20 ms timeout), computes only on a new frame with dt from the frame's `sim_time_ns` (0 < dt ≤ 50 ms, else 2 ms and a cleared integrator), writes `TETHER_PUT_CMD` with `heartbeat` = frame number. A timeout is "data stale", not "controller dead": the loop keeps beating.
- **Health out:** every pass sends a pulse to `tether_kicker` packing a beat counter, the CPU permille of the last closed CPU window, `data_stale` and `budget_blown` (`include/tether_health.h`). With `-H` it also calls `ham_heartbeat()` at most every 100 ms, and not while the budget is blown, so a runaway controller looks dead to HAM.
- **Faults in:** a priority-20 thread owns `name_attach("tether_flightctl")` and accepts `struct tether_fault_msg` (`include/tether_fault.h`): CRASH (SIGSEGV), HANG (the control thread blocks forever; the process stays alive), OVERRUN (extra CPU per pass for a time), SEU (flip one bit of the designated state block). It replies before acting, so a sender never blocks on a dying process. `apps/seu-inject` (one-shot mode for now) sends one message.
- **SEU detection:** before every step the parameters and reference are compared with golden copies made at start-up, and the integrator is range-checked against the same bound `hover_step` clamps to. A detected flip emits `SEU_DETECTED` and calls `abort()`: fail-stop, so HAM restarts a clean process (tier 1). A flip in a low integrator bit can go undetected; that is a real outcome to count, not a bug.
- **Least privilege:** the device, the fault channel, HAM and the scheduler are set up first; then `setgid`/`setuid` (`-g`/`-u`) and `procmgr_ability` deny+lock for root and non-root on IO, MEM_PHYS, INTERRUPT, SPAWN, SETUID, SETGID, PRIORITY and PATHSPACE. A self-check then expects `ThreadCtl(_NTO_TCTL_IO)` to fail with EPERM and `open("/dev/wdt0")` to fail, and logs `LEAST_PRIV`.
- **Events:** JSON Lines through `TETHER_EVENT` (event ring, BRIDGE-04) and `trace_logf()` at the same points, only on transitions (plus `FEATURES` every 10 ms with `-F`). `t_mono_ns` is the guest's CLOCK_MONOTONIC; the host converts it (CLOCK-01).
- **Provisional:** the CPU window (500 ms, blown above 500 permille) and the HAM settings (1 s, hpdl 1, hpdh 2) wait for THRESH-02.
- **Status 2026-12-04:**
  - host tests: `test_flightctl_core` 249 checks pass, plus the plant-constant test; all host tests pass (76 Python tests);
  - negative controls: 48 deliberate breakages of `flightctl_core.c` and `tether_health.h`, all caught. The first round left one uncaught (a parameter check cut down to the first parameter); Claude added a test that flips every bit of the parameters and the reference one by one;
  - `qcc -Vgcc_ntox86_64 -Wall -Wextra -Werror` builds `flightctl` and `seu-inject` against SDP 8.0.6 on the first try;
  - QEMU run: not yet (FC-02).

**FC-02 (2026-12-04, Claude): the QEMU test plan for `flightctl`. Pass rules fixed before the run.** Runner `apps/flightctl/test/run_fc_qemu.py`, result `results/fc-qemu.json`, one run, QEMU/KVM nested in WSL2.
- **Set-up:** image with `flightctl` and `seu-inject`; `wdt-i6300esb` running but never armed (so `/dev/wdt0` exists; the LOCK bit is never set); `devp-ivshmem` started with `-g` set to the non-root test user's group, so `flightctl` can reopen `/dev/tether0` after dropping to that user; host `sim_bridge.py --publish-every 2 --pace realtime --log ... --json ... --record-traj ...`, no fake guest. `flightctl` runs as `-u U -g G` (the non-root test user) unless a step says otherwise. Host times come from the simulator's JSONL log (host clock); time differences between two `flightctl` events use their guest stamps and are labelled "guest" (CLOCK-01).

| # | Step | Pass rule |
|---|---|---|
| 1 | Bad options | `flightctl -P 0` and `flightctl -H -h 999` exit 2 |
| 2 | Start-up and least privilege | `LEAST_PRIV` has `ok:true`, `io_errno` 1 (EPERM), `wdt_errno` 13 (EACCES); `START` shows uid U and `sched:"sporadic"`; every `flightctl` record in the host log has a non-null `t_guest_host_ns` |
| 3 | Negative control: the self-check can fail | `flightctl -n 5` as root: `LEAST_PRIV` has `ok:false` and `wdt_errno` 0; `wdtctl status` still shows the watchdog not armed |
| 4 | Hover from QNX | Sim 45 s, `flightctl -n 60` (outlives the sim). ESC reaches GUEST (`armed_fresh_cmds`) within 3 s of `START` (host clock). At the sim's end: `final_pos` within 0.10 m of (0, 0, 1), `final_tilt_deg` < 5, `esc_mode` GUEST, `unsafe_cmds` 0, `safe_entries` 0, `missed_frames` ≤ 1 % of the steps after arming (**replaced by FC-02a:** frames never answered ≤ 1 % and host steps with a command ≥ 3 ms old ≤ 1 %; `missed_frames` reported only), `evring_bad_json` 0, `evring_resyncs` 0. `EXIT`: `budget_blown_windows` 0, `events_dropped` 0. Reported, no limit: `max_stale_ms`, `DATA_STALE` episodes and their `stale_ms` |
| 5 | Scheduling | During step 4, `pidin` shows the control thread at priority 40 with the sporadic policy and the fault thread at 20 FIFO (raw lines recorded) |
| 6 | Validation | While flying: `seu-inject once -f overrun -i 1 -a 0 -b 1500`, `-f crash -i 2 -a 5`, `-f seu -i 3 -a 2048` each return `ok:false`, errno 22 (EINVAL); no `FAULT_RX` for them; the flight continues (ESC GUEST, no safe entry) |
| 7 | OVERRUN | `-f overrun -i 10 -a 3000 -b 1500`: `FAULT_RX` and `FAULT_OVERRUN_BEGIN` with fault_id 10; `BUDGET_BLOWN` (fault_id 10, tier 2) within 1.5 s of BEGIN (guest); `FAULT_OVERRUN_END` 2.9–3.3 s after BEGIN (guest); `BUDGET_OK` within 1.5 s of END (guest); the process is still running afterwards. Reported, no limit: largest position error during the overrun |
| 8 | SEU detected, fail-stop | `-f seu -i 20 -a 62` (exponent bit of `mass`): `SEU_FLIP` (bit 62) then `SEU_DETECTED` (fault_id 20, tier 1, `check` 1), and the process ends by SIGABRT. Restarted by the runner, it flies again: within 0.10 m of (0, 0, 1) 10 s later. The same with `-a 1982` (exponent bit of `ref.pos[2]`): `check` 2. Reported only: `-a 1600` (lowest bit of `integ[0]`), detected or not. (The block is 256 bytes: parameters at bits 0–1599, integrator 1600–1791, reference 1792–2047.) |
| 9 | CRASH | `-f crash -i 30`: `ok:true`; `FAULT_RX` and `FAULT_CRASH` (fault_id 30, tier 1) in the host log; the process ends by SIGSEGV |
| 10 | HANG | `-f hang -i 40`: `ok:true`; `FAULT_HANG` (fault_id 40, tier 2); 2 s later the process still exists and the simulator receives no new commands (`fresh_cmds` does not rise); the runner then kills it |
| 11 | Clean stop and driver restart | (a) SIGTERM: `EXIT` with its counters and exit status 0. (b) While flying, `devp-ivshmem` is killed and restarted 1 s later: `DEVP_ERROR`, then `DATA_RESUMED` within 2 s of the restart, without restarting `flightctl` |

- No HAM and no kicker in this run: they come next (SCHED-05). The kicker's absence shows as one `KICKER_WAIT` event; nothing else may depend on it.

## Design notes derived from the facts above

- **DECISION (driver register access):** `wdt-i6300esb` uses 8-bit config writes for LOCK, 16-bit config writes for CONFIG, 32-bit MMIO writes for preloads, 16-bit MMIO writes for kick and flag clear, and a 16-bit MMIO read for boot cause (QEMU-WDT-03, -04, -07, -08). **Amended 2026-12-02 (ENV-06): the two config writes must go through the device's ECAM page as real 1- and 2-byte stores; `pci_device_cfg_wr8/16` arrive as 32-bit writes and do nothing in the model.**
- **DECISION (stage-1 interrupt type):** set CONFIG bits 0–1 to 3 (disabled), because stage 1 has no guest-visible effect in QEMU anyway (QEMU-WDT-09). Whether to keep type 0 for the stderr marker is in `docs/future-work.md`.
- **DECISION (never set LOCK bit 0 in development):** once locked, the watchdog cannot be disabled until VM reset (QEMU-WDT-04).

### SOFIE-04 definitions (fixed Dec 13, before any training or held-out data)

- **Campaigns:** `run_campaign_qemu.py --mix ... --features`. Training seed 13, held-out seed 17, smoke runs other seeds (not used as data). The ramp is drawn from the seed and the fault number. The creep overrun peaks at 1500 µs of extra CPU per pass (as the step overrun) and holds 3 s. A creep stall passes if the watchdog bites between ramp + 0.5 s and ramp + 1.5 s.
- **Slopes:** each of the 12 values minus its value 5 windows earlier, within one controller process (its first window while it has fewer). `FEATURES` is unchanged: the host computes the slopes from the logged windows for training and scoring, and `flightctl-ai` computes the same ones itself.
- **Baselines:** CPU ≥ 226 permille (SOFIE-03's level); CPU slope ≥ the level with the best window F1 on the training data.
- **Warning:** a run of windows at or above the threshold (SOFIE-03's grouping). True if it starts between a fault's onset and its detection, false otherwise. Normal flight is the windows outside faults, 10 ms each.
- **Lead:** detection (kicker for the creep overrun, QMP `WATCHDOG` for the creep stall) minus the first warning at or after onset; a fault without a warning counts as 0. In the smoke run the kicker reported `HANG` in one of two creep stalls before the watchdog bit, so the lead over the kicker's detection is reported for those as well (not part of "better").
- **"Better":** on the held-out creep faults pooled, a longer median lead than both baselines and no more false warnings than either.

**SOFIE-04 result (2026-12-14, Gemini): held-out window AUC 0.876, warns on 50/50 `creep-stall` (median 2.94 s before QMP `WATCHDOG`), `mlp_better_than_both_baselines: false`.** `results/sofie-predictor-04.json`, `results/campaign-mix-400-13.json`, `results/campaign-mix-200-17.json`, `tools/sofie/predictor/model-sofie04.json`. QEMU/KVM nested in WSL2, comparisons only. `results/campaign-1000.json` and all SOFIE-03 files stay untouched.
- **Campaigns (`--features`):**
  - Training (`seed 13`, 400 faults: 100 `creep-overrun`, 100 `creep-stall`, 50 each of `crash`, `hang`, `overrun`, `stall`): **398 of 400 passed**, 0 tier-1/2 escalations to a bite, 0 VM stalls over 100 ms. Both counted failures recovered and stayed in the data: fault 240 (`creep-stall`, ramp 5,439 ms) bit at 7,042.1 ms (103 ms past `ramp + 1.5 s`), then reset, landed and re-armed; fault 316 (`crash`) crossed the 300 ms host ESC staleness timeout (209.3 ms detection, 124.4 ms recovery) and handed back in the air. Model and thresholds were committed (`9b39194`) before `seed 17` ran.
  - Held-out (`seed 17`, 200 faults: 50 `creep-overrun`, 50 `creep-stall`, 25 each of `crash`, `hang`, `overrun`, `stall`): **200 of 200 passed**, 0 tier-1/2 escalations to a bite, 0 VM stalls over 100 ms.
- **Held-out scores (`seed 17`, 133,995 windows used, 33,816 positive, 0.278 h = 1,001.8 s of normal flight outside faults):**

| Held-out metric (`seed 17`) | 24→16→1 MLP (`p ≥ 0.656`) | `cpu_permille` (`≥ 226`) | 5-window CPU slope (`≥ 5.5`) |
|---|---|---|---|
| Overall window AUC | **0.876** | 0.719 | 0.653 |
| True warnings / total warnings (precision) | 310 / 492 (0.630) | **166 / 166 (1.000)** | 4,572 / 11,554 (0.396) |
| False warnings (per hour of normal flight) | 182 (654 / h) | **0 (0 / h)** | 6,982 (25,090 / h) |
| Pooled creep median lead (100 creep faults) | 3,231.5 ms (3.23 s) | 848.5 ms (0.85 s) | 4,034.5 ms (4.03 s) |
| `creep-overrun` (50): AUC / recall / median lead over kicker `OVERRUN` | 0.990 / 50 of 50 (1.00) / **3.49 s** | 0.995 / 50 of 50 (1.00) / 2.44 s | 0.827 / 50 of 50 (1.00) / 3.54 s |
| `creep-stall` (50): AUC / recall / median lead over QMP `WATCHDOG` | **0.734** / **50 of 50 (1.00)** / **2.94 s** | 0.376 / 0 of 50 (0.00) / 0.0 s | 0.494 / 50 of 50 (1.00) / 4.75 s |
| `creep-stall`, the 14/50 caught by kicker first (median 1.15 s before `WATCHDOG`): median lead over kicker | **2.17 s** | 0.0 s | 4.43 s |
| `overrun` (25): AUC / recall / median lead over kicker `OVERRUN` | 0.997 / 25 of 25 (1.00) / 1.25 s | 0.997 / 25 of 25 (1.00) / 1.25 s | 0.523 / 25 of 25 (1.00) / 1.25 s |
| `hang` (25): AUC / recall / median lead over kicker `HANG` | 0.443 / 1 of 25 (0.04) / 0.0 s | 0.564 / 0 of 25 (0.00) / 0.0 s | 0.570 / 3 of 25 (0.12) / 0.0 s |
| `stall` (25): AUC / recall / median lead over QMP `WATCHDOG` | 0.524 / 0 of 25 (0.00) / 0.0 s | 0.158 / 0 of 25 (0.00) / 0.0 s | 0.207 / 0 of 25 (0.00) / 0.0 s |

- **Verdict under the fixed rule (`mlp_better_than_both_baselines: false`):** the MLP is **not** called better than both baselines. Against `cpu_permille ≥ 226`, using all 24 timing/scheduling/slope features lets the MLP warn on 50 of 50 gradual guest stalls a median 2.94 s before QMP `WATCHDOG` (where `flightctl`'s own CPU stays low, so the CPU threshold warns on 0 of 50), at the cost of 182 false warnings (654/h) vs 0. Against the 5-window CPU-slope rule (`≥ 5.5` permille), the MLP cuts false warnings by 38× (654/h vs 25,090/h, AUC 0.876 vs 0.653), while the noisy slope trigger's near-constant firing gives a larger raw lead number (4.03 s vs 3.23 s). Sudden hangs (1/25) and sudden stalls (0/25) still give effectively no warning.
- **On QNX (`flightctl-ai -F`):** 24→16→1 SOFIE header (`kNoWeightFile`, no `SOFIE_common.hxx`) built with `qcc -Werror` and `q++`; host C++ vs Python parity differed by 0 permille across 60 windows and 2 starts; mean guest inference time **412–426 ns** (`CLOCK_THREAD_CPUTIME_ID`, 10,000 calls at each of 4 starts including HAM restarts and watchdog reboot); 3 of 3 live smoke faults (2 `creep-overrun`, 1 `creep-stall`) warned and passed. Advisory only; never actuates.

## BLACKBOX: zero-thread Ring-0 BAR2 flight recorder and cross-reset `.kev` resurrector (2026-12-14)

**BLACKBOX-01 (2026-12-14, DECISION; pass rules fixed before the counted QEMU run).** Opt-in `-T` mode in `drivers/devp-ivshmem` (`include/tether_ktrace.h`, `drivers/devp-ivshmem/ktrace_core.{h,c}`, `host/bridge/ktrace.py`, `tools/blackbox/run_blackbox_qemu.py` → `results/blackbox-qemu.json`).
- **Scope and baseline isolation:** existing v1 ABI (`0x000000..0x011008`, `TETHER_ABI_VERSION = 1`) and all committed result files stay untouched. Without `-T`, `devp-ivshmem` maps `TETHER_SHM_MIN` (`69,640` B) and runs zero new branches. Passive/observational only: zero actuation, never sets the `i6300esb` `LOCK` bit, makes no certification claim, and keeps guest `RDTSC` / guest `CLOCK_MONOTONIC` / host `CLOCK_MONOTONIC` clocks separate (`CLOCK-01`).
- **Architecture (`0x012000..0x23FFFF` in 4 MiB BAR2):**
  - Single-process topology inside `devp-ivshmem -T` (avoids `PCI_ERR_ATTACH_OWNED` on `1af4:1110`); zero `libtracelog.so.1` dependency.
  - 5-step Ring-0 `TraceEvent` arming (`_NTO_TRACE_LOGGER_ATTACH(NULL, NULL)` → `_NTO_TRACE_SETBUFFER` onto `bar2_phys + 0x040000` [Bank A, `1.0 MiB`] or `bar2_phys + 0x140000` [Bank B, `1.0 MiB`] → `_NTO_TRACE_SETRINGMODE` → wide `PROCESS`/`THREAD`/`COMM` + `INT`/`SYSTEM`/`USER` + wide `__KER_SIGNAL_KILL` → `_NTO_TRACE_START`), running with **0 user-space reader threads** (`procnto-smp-instr` writes directly to BAR2 in Ring-0).
  - Volatile `/dev/shmem/tether_ktrace_nonce` paired with BAR2 `boot_nonce` discriminates a mid-boot driver restart (`slay devp-ivshmem` → 0 false autopsies, prior frozen vault preserved) from a true VM hardware reset (`active_bank ^= 1` → 0-byte, 0 ns freeze of the crashed 1.0 MiB bank).
  - Live 128-entry PID directory seeded from `/proc/<pid>/exefile` and updated via `PROCMGR_EVENT_PROCESS_CREATE` pulses on `dpp`, plus boot preamble snapshot and non-destructive `_TRACECOOKIE` (`0xe6e6e6e6`) partial-buffer sealing + zero-newline `.kev` synthesis (`TRACE_HEADER_BEGIN::...TRACE_HEADER_END::` + raw `_syspage_ptr`).
- **Pre-registered 6-scenario QEMU pass rules (`results/blackbox-qemu.json`, QEMU/KVM nested in WSL2):**
  1. **`STALL-01` dual-vCPU max-FIFO freeze (`seu-inject stall -d 3000`):** host QMP `WATCHDOG` hook extracts `watchdog-bite.kev` and emits `HOST_BLACKBOX_AUTOPSY` in `decode_ms_host < 5.0` ms during 0.4 m/s safe descent; post-reboot `devp-ivshmem -T` flips banks and `tetherctl autopsy` / `tetherctl dump-kev` corroborate `verdict == "VCPU_STARVATION"`, `culprit == "seu-inject"`, `culprit_prio >= 250`, `victim == "kicker"`, `starved_ms >= 500.0`, `events >= 10000`, `evring_bad_json == 0`; QNX SDP `traceprinter -f` exits `0` with `0` error/corrupt lines and resolves `seu-inject`, `kicker`, and `flightctl`.
  2. **`KD-01` supervisor kill (`slay -s KILL kicker`):** `flightctl` continues 500 Hz flight for ~1 s until watchdog bite; `1.0 MiB` bank preserves the initial `SIGKILL` without wrap loss; both `< 5.0` ms host QMP autopsy and post-reboot guest `tetherctl autopsy` classify `verdict == "SUPERVISOR_KILLED"`, `victim == "kicker"`, `signal_num == 9`, `kill_to_bite_ms` in `[700.0, 1500.0]`, and `flightctl_frames_after_kill >= 100`; `traceprinter -f` exits `0` with `0` errors.
  3. **Restart storm (`too_many_recoveries`):** 4 rapid `flightctl` crashes trigger `KICKS_WITHHELD` (`too_many_recoveries`) and watchdog bite; both `< 5.0` ms host QMP autopsy and post-reboot guest `tetherctl autopsy` classify `verdict == "RESTART_STORM"` with `respawns >= 3` and distinct respawned `flightctl` PIDs preserved via `PROCMGR_EVENT_PROCESS_CREATE`; `traceprinter -f` exits `0` with `0` errors.
  4. **Negative control (same-boot `slay -s KILL devp-ivshmem`):** killing and restarting `devp-ivshmem -T` within the same guest boot matches `/dev/shmem/tether_ktrace_nonce`, emits `0` false `WATCHDOG_AUTOPSY` events, preserves the prior-reset frozen vault intact in `tetherctl autopsy`, and `flightctl` resumes (`DATA_RESUMED`).
  5. **`PAUSE-01` empirical closure:** in-place trailing-30 ms Ring-0 scan completes in `scan_duration_ns < 60000` (`< 60 µs`, guest `CLOCK_MONOTONIC`), classifies normal guest scheduling activity as `GUEST_PREEMPTION` (`events_in_gap > 0`, `irqs_in_window > 0`), and classifies a `>= 5 ms` host-contended vCPU pause (no `SIGSTOP`, no QMP `stop`) as `HYPERVISOR_VCPU_STEAL` (`events_in_gap == 0` across a multi-ms `RDTSC` jump).
  6. **500 Hz control-loop overhead A/B (`-T` off vs `-T` on):** `devp-ivshmem -T` adds `0` user-space reader threads (`pidin` thread count `1 == 1`), and both `-T` off and `-T` on satisfy `GATE-01` 500 Hz limits (`>= 495.0` answers/s, missed frames `<= 1.0 %`, echo `p99 < 10.0` ms).

**BLACKBOX-01 result (2026-12-14, Gemini): 6 of 6 QEMU scenarios passed (`results/blackbox-qemu.json`), QNX SDP 8.0.6 `traceprinter -f` exit 0 with 0 errors across all reset modes, 2.13–2.21 ms host QMP decode, and `PAUSE-01` empirically closed in 13.7–48.6 µs.** Commit `5b213c5`, QEMU 8.2.2, QNX SDP 8.0.6, MuJoCo 4.0.1; **QEMU/KVM nested in WSL2**, comparisons only, single clock per number (`CLOCK-01`). All baseline JSONs (`campaign-1000.json`, `SOFIE-03`, `SOFIE-04`, `devp-qemu.json`) untouched; non-`-T` `run_devp_qemu.py` re-verified **11 of 11 pass** (`499.9` answers/s, echo p99 `2.23 ms`) in `/tmp`.
- **QNX 8.0 Ring-0 binary layout findings verified by `traceprinter -f`:** (a) in every 16-byte `traceevent_t` (`header, data[0..2]`), `data[0]` is always the 32-bit `RDTSC` LSB — including `_TRACE_STRUCT_CC` and `_TRACE_STRUCT_CE` continuation slots, where `data[1..2]` carry the 2 payload words; (b) in SMP ring mode (`procnto-smp-instr`), `tb->h.seq_buff_num` is per-vCPU while `RDTSC` (`QTIME_FLAG_GLOBAL_CLOCKCYCLES`) is global, so exported `.kev` buffers are ordered chronologically by `first_tsc` after a synthesized `sequence = 0` `PROCCREATE_NAME` directory `tracebuf` built from BAR2 `preamble->pids[]` (`PROCMGR_EVENT_PROCESS_CREATE` + `/proc/<pid>/exefile`).
- **Measured scenario results (`results/blackbox-qemu.json`, 0 VM stalls > 100 ms):**
  1. **`STALL-01` (`seu-inject stall -d 3000`):** host QMP decoded Bank A in **2.211 ms** (**2.898 ms** total extract, host clock) during 0.4 m/s safe descent (`1,040,299` B `watchdog-bite.kev`, `64` ring buffers, `63,255` Ring-0 events, `2,992.4 ms` `guest_tsc` span). Both host QMP and post-reboot guest `tetherctl autopsy` / `evring` reported `VCPU_STARVATION`: `seu-inject` (`pid=335897`, `tid=3`, `prio=253`, `SCHED_FIFO`) hogged `vCPU0=977 / vCPU1=999` permille while `kicker` (`pid=327702`) sat ready-starved for **1,424.1 ms** (`guest_tsc`). Guest `tetherctl dump-kev` exported **1,040,299 B** (exact size parity); `traceprinter -f` exited `0` with **0** errors (**37,068** decoded lines, resolving `seu-inject`, `kicker`, `flightctl`, `devp-ivshmem`, `wdt-i6300esb`).
  2. **`KD-01` (`slay -s KILL kicker`):** host QMP decoded Bank B in **2.132 ms** (**2.743 ms** total, host clock; `1,036,795` B `.kev`, `64` buffers, `62,822` Ring-0 events, `1,392.0 ms` `guest_tsc` span). Both host and post-reboot guest reported `SUPERVISOR_KILLED`: `slay` (`pid=385049`) sent `SIGKILL` (`sig=9`) to `kicker` (`pid=319510`) **980.0 ms** (`guest_tsc`) before the bite while `flightctl` ran **962** Ring-0 thread-run events at 500 Hz with zero ring-wrap loss of the initial `SIGKILL`. `traceprinter -f` exited `0` (**0** errors, **38,175** lines).
  3. **`RESTART_STORM` (`too_many_recoveries`):** host QMP decoded Bank A in **2.131 ms** (**2.637 ms** total, host clock; `1,027,467` B `.kev`, `64` buffers, `62,616` events). Both host and post-reboot guest reported `RESTART_STORM`: **4** `flightctl` deaths/respawns across **5** distinct PIDs (`[331800, 348184, 364567, 372760, 389143]`) tracked live via `PROCMGR_EVENT_PROCESS_CREATE` before `kicker` logged `KICKS_WITHHELD`. `traceprinter -f` exited `0` (**0** errors, **39,384** lines).
  4. **Same-boot `slay -s KILL devp-ivshmem` negative control:** `/dev/shmem/tether_ktrace_nonce` matched BAR2 `boot_nonce`, incrementing `same_boot_restarts` (`0 → 1`), keeping `active_bank = 1` and `frozen_bank = 0`, emitting **0** false `WATCHDOG_AUTOPSY` events, preserving Bank A's `VCPU_STARVATION` autopsy intact, and resuming `flightctl` (`DATA_RESUMED`) without restart.
  5. **`PAUSE-01` empirical closure:** normal hover `tetherctl snap-pause` scanned the 2 active head buffers in **13.7 µs** (`13,735 ns`, guest `CLOCK_MONOTONIC`) and reported `GUEST_PREEMPTION` (max `RDTSC` gap `0.08 ms`, `201` Ring-0 events, `3` IRQs). Under host Linux CFS CPU oversubscription (no `SIGSTOP`, no QMP `stop`), `devp-ivshmem -T` scanned in **28.4–48.6 µs** (guest `CLOCK_MONOTONIC`) and reported `HYPERVISOR_VCPU_STEAL`: **13.57 ms** (`evring`, `tick_late=6.33 ms`) and **16.08 ms** (`BAR2`, `tick_late=7.23 ms`) single-step `RDTSC` jumps on `vCPU0` with **0** Ring-0 guest kernel/IRQ events (`events_in_gap = 0`), confirming the 5–22 ms guest pauses in WSL2/KVM are hypervisor vCPU steal rather than QNX kernel or driver stalls.
  6. **500 Hz overhead A/B (`-T` off vs `-T` on, 12 s each):** `pidin` confirmed **1** driver thread (**0** user-space reader threads) in both modes; both achieved **499.83 answers/s** (`5,998 / 5,999`, `0.017 %` missed) with echo p50 **2.01 ms** (`0.00 ms` delta) and echo p99 **3.05 ms** (`-T` off) vs **2.99 ms** (`-T` on, `-0.06 ms` delta, guest clock).

## LINKGUARD: zero-backoff PCI driver self-healing and sub-tick polling (2026-12-15)

**LINKGUARD-01 (2026-12-15, DECISION; pass rules fixed before the counted QEMU run).** Opt-in LinkGuard self-healing and sub-tick polling across `drivers/devp-ivshmem` (`-H` HAM `CONDDEATH` self-attach + orderly `SIGTERM` detach, `-S` 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE` sub-tick polling, `drivers/common/pcimap.c` bounded `PCI_ERR_ATTACH_OWNED` retry), `apps/flightctl` (`-L`/`-G` `PROCMGR_EVENT_PATHSPACE` zero-backoff reopen), and `apps/kicker` (`-L` transparent `/dev/tether0` reopen before `TETHER_EVENT` and `TETHER_SET_FLAGS`), verified by `tools/linkguard/run_linkguard_qemu.py` → `results/linkguard-qemu.json`.
- **Scope and baseline isolation:** existing v1 ABI (`0x000000..0x011008`, `TETHER_ABI_VERSION = 1`), `include/tether_bridge.h`, `drivers/wdt-i6300esb/`, `tools/sofie/`, and all 32 pre-existing `results/*.json` files stay untouched. Without `-H`/`-S`/`-L`, non-LinkGuard execution is unchanged (`run_devp_qemu.py` non-flag regression re-verified). Passive/observational telemetry only: never sets the `i6300esb` `LOCK` bit, makes no certification claim, and keeps guest `CLOCK_MONOTONIC` and host `CLOCK_MONOTONIC` clocks separate (`CLOCK-01`).
- **Pre-registered 5-scenario QEMU pass rules (`results/linkguard-qemu.json`, QEMU/KVM nested in WSL2):**
  1. **Calm-hover PCI driver crash (`slay -s SEGV devp-ivshmem` under `-T -H`, `flightctl -H -L`, `kicker -L`):** `LEAST_PRIV` `ok:true` in both `flightctl` (`io_errno == 1`, `wdt_errno == 13`) and `kicker` (`io_errno == 1`); HAM `CONDDEATH` respawns `devp-ivshmem` (new PID); `flightctl` logs `DATA_RESUMED` with `stale_ms < 50` (guest clock) without restarting `flightctl`; host ESC stays `GUEST` (`safe_entries == 0`, `max_stale_ms < 100.0`); `0` false `WATCHDOG_AUTOPSY` events (`same_boot_restarts` increments) and `0` QMP `WATCHDOG` events.
  2. **Crosswind PCI driver crash (`slay -s KILL devp-ivshmem` under active `2.0 N` lateral wind push):** `devp-ivshmem` respawns (new PID); `flightctl` logs `DATA_RESUMED` with `stale_ms < 50` (guest clock) without restarting `flightctl`; host ESC stays `GUEST` (`safe_entries == 0`, `0` `esc_cmd_stale`); post-crash altitude stays `z_min >= 0.90 m` (sag `<= 0.10 m`) and `max_tilt_deg < 20.0` (`ESC-04`), stabilizing near `(0,0,1)` m (`final_dist_to_ref_m < 0.25 m`).
  3. **Post-driver-crash Tier-2 `kicker -L` hot-heal (`seu-inject once -f hang` without restarting `kicker`):** `kicker` detects `HANG` (`tier == 2`), reopens `/dev/tether0`, logs `SAFE_REQ_SET` with `ok == true` (`errno == 0`), kills `flightctl`, HAM respawns `flightctl`, `kicker` logs `RECOVERED` + `SAFE_REQ_CLEARED` (`ok == true`), and host ESC completes in-air hand-back (`handbacks >= 1`, returns to `GUEST`) with `0` QMP `WATCHDOG` events.
  4. **Orderly `SIGTERM` detach negative control (`slay -s TERM devp-ivshmem`):** `devp-ivshmem -H` detaches from HAM before exiting and does NOT respawn (`0` `devp-ivshmem` processes 500 ms later).
  5. **Sub-Tick `-S` 500 Hz A/B (`devp-ivshmem -H` 1 ms tick wheel vs `devp-ivshmem -H -S` 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE`, 12 s each):** both pass `GATE-01` (`rate_hz >= 495.0`, `missed_share <= 0.01`, `echo_p99_ns < 10_000_000`), `-S` tick count is `>= 1.8x` non-`-S` tick count (proving 2 kHz sub-tick scheduling), and guest `echo_p50_ns`, `echo_p99_ns`, and `tick_late_max_ns` are recorded.

**LINKGUARD-01 result (2026-12-15): 5 of 5 QEMU scenarios passed (`results/linkguard-qemu.json`), `4 ms` guest `DATA_RESUMED` with `0` ESC `SAFE` entries under both calm hover and `2.0 N` crosswind, and `-42%` max tick lateness with `-S`.** Commit `2ec1074`, QEMU 8.2.2, QNX SDP 8.0.6, MuJoCo 4.0.1; **QEMU/KVM nested in WSL2**, comparisons only, single clock per number (`CLOCK-01`). All baseline JSONs (`campaign-1000.json`, `blackbox-qemu.json`, `SOFIE-03`, `SOFIE-04`, `devp-qemu.json`) untouched; non-flag `run_devp_qemu.py` regression re-verified **11 of 11** (commit `1845fe0`).
- **Measured scenario results (`results/linkguard-qemu.json`, 0 VM stalls > 100 ms):**
  1. **Calm-hover PCI driver crash (`slay -s SEGV devp-ivshmem` under `-T -H`, `flightctl -H -L`, `kicker -L`):** `LEAST_PRIV` `ok:true` in `flightctl` (`io_errno == 1`, `wdt_errno == 13`) and `kicker` (`io_errno == 1`). HAM `CONDDEATH` respawned `devp-ivshmem` (`pid 323605 -> 352281`); `PROCMGR_EVENT_PATHSPACE` reconnected `flightctl` (`pid 331800` unchanged) with **`DATA_RESUMED` `stale_ms = 4` ms** (guest clock, vs `1,099 ms` baseline). Host ESC stayed **`GUEST`** (`safe_entries = 0`, `esc_max_stale_ms = 25.0 ms` host sim time), `0` QMP `WATCHDOG` events, and `0` false `WATCHDOG_AUTOPSY` events (`same_boot_restarts: 0 -> 1`).
  2. **Crosswind PCI driver crash (`slay -s KILL devp-ivshmem` under active `2.0 N` lateral wind push):** `devp-ivshmem` respawned (`pid 352281 -> 393237`); `flightctl` (`pid 331800` unchanged) logged **`DATA_RESUMED` `stale_ms = 4` ms** (guest clock); host ESC stayed **`GUEST`** (`safe_entries = 0`, `0` `esc_cmd_stale`, `esc_max_stale_ms = 25.0 ms` host sim time), `0` QMP `WATCHDOG` events; post-crash `z_min = 1.0208 m` (`z_sag_max_m = 0.0 m`), `max_tilt_deg = 14.698°` (`< 20°` `ESC-04`), stabilizing at `0.0544 m` from `(0, 0, 1)` m.
  3. **Post-driver-crash Tier-2 `kicker -L` hot-heal (`seu-inject once -f hang` without restarting `kicker`):** `kicker` (`pid 327702` unchanged) detected `HANG` (`tier = 2`, `beat_age_ms = 348`), reopened `/dev/tether0`, logged **`SAFE_REQ_SET` `ok:true, errno:0`**, killed `flightctl` (`331800`), HAM respawned `flightctl` (`pid 430104`), `kicker` logged `RECOVERED` (`recovery_ms = 149` guest clock) + `SAFE_REQ_CLEARED` (`ok:true, errno:0`), and host ESC completed in-air hand-back (`handback_in_air`, `handbacks: 0 -> 1`, `0` QMP `WATCHDOG` events).
  4. **Orderly `SIGTERM` detach negative control (`slay -s TERM devp-ivshmem`):** `devp-ivshmem -H` (`pid 311316`) cleanly detached from HAM and removed `/dev/tether0` (`0` respawns after `600 ms`).
  5. **Sub-Tick `-S` 500 Hz A/B (`-H` 1 ms tick wheel vs `-H -S` 500 µs `TIMER_TOLERANCE(10 us)` + `TIMER_PRECISE`, 12 s each):** `1` driver thread in both; **`499.67` vs `499.75` answers/s**, `38,886` vs `19,347` ticks (**`2.01x`**), missed frames **`0.050 % -> 0.033 %`** (`5,996/5,999` vs `5,997/5,999`), guest echo `p50` **`2.01 ms` vs `2.01 ms`**, **`echo p99` `3.17 ms -> 2.61 ms` (`-560 µs`)**, and **`driver_tick_late_max` `2.02 ms -> 1.17 ms` (`-42%`, `2,017,362 ns -> 1,172,111 ns`)**.

