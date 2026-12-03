# TETHER progress report 4

Written by Claude Code. It covers everything since progress report 3 and gives the overall status. Sources: git history, the results files in `results/`, the kill-test gate file in `docs/gates/`, `docs/decisions.md`, and a fresh run of all host tests for this report.

## Good or bad? The short answer

- **Very good, and the most important part:** both of TETHER's QNX drivers are written, and **both passed every test on real QNX inside QEMU on their first run** (11 of 11 steps each). These two drivers are the heart of the "Low-level Software" entry, and they were the biggest risk in the plan.
- **Good:** the 1,000-per-second problem from report 3 is solved. At 500 per second, with QNX waiting for each new message the way a real flight controller waits for its sensor, almost nothing is missed.
- **Good:** the hidden QNX detail behind the watchdog finding (ENV-06) is now pinned down exactly. It becomes the hook of the codelab.
- **Ahead of the re-plan:** the re-plan gave the two drivers about two days. Both are done and verified.
- **Still ahead, and still the hard part:** the flight controller on QNX, the kicker and HAM, and then the full demo three times in a row.
- **How far:** about **50% of the plan's total work** (about 40% at report 3).

---

## What happened since report 3, in order

1. **Your decisions recorded:** rerun the timing test at 500 per second, move the end-to-end gate later (re-plan SCHED-04), keep the SOFIE predictor as a gated extra, make the watchdog finding the codelab's hook, keep the repo private until the planned day, and the presentation rules for the video, README and Devpost.
2. **Timing test (b) rerun at 500 per second:** passed with the new "wait for a new message" loop (details below).
3. **The watchdog finding pinned down:** exactly which QNX call widens the small writes, and whether a correct-size call exists (none that a normal driver can use).
4. **Watchdog driver (`/dev/wdt0`)** written by Gemini, reviewed and broken on purpose by Claude, then **passed 11 of 11 steps on QNX**.
5. **Shared-memory driver (`/dev/tether0`)** written by Gemini. Claude's review found **two real bugs**, Gemini fixed them, and then it **passed 11 of 11 steps on QNX**.
6. **Two small QNX command-line tools** to drive and test the drivers: `wdtctl` and `tetherctl`.
7. **The plan files updated** so they all agree: the gate moved later, the control loop runs at 500 per second, and the codelab title is now about the watchdog.

---

## Timing test (b) at 500 per second: PASSED

Report 3 ended with the mailbox problem: the simulator dropped a letter every 1 ms, QNX checked every 1 ms, and the two kept slipping out of step.

**What we tried, in order:**

| Try | Result |
|---|---|
| Plain 500 per second (QNX checks on its own beat) | ❌ still missed 8.6% |
| Was the "slipping out of step" explanation right? (a check fixed before the run) | ✅ **confirmed**: 92.9% of the misses sat right next to a double read |
| **QNX checks every 1 ms, but only works when a new letter has arrived** | ✅ **passed** |

The last row is how a real flight controller works: it waits for "new sensor data ready", then computes. Its numbers, against the limits you approved before the run:

| Check | Limit | Result |
|---|---|---|
| Messages missed | at most 1% | ✅ 0.013% |
| Answers per second | at least 495 | ✅ 498.8 |
| Round trip (p99) | under 10 ms | ✅ 2.14 ms |
| QNX waking up late | under 2 ms | ✅ at most 0.42 ms |

**Verdict: GO, at 500 per second.** 500 per second is a normal rate for drone control, and the README will say so openly.

**Small caveats, written down:**
- Once, QNX paused for 10 ms and the test tool's own counter didn't notice. So the flight controller and the kicker will measure "how old is my latest data" themselves instead of trusting a counter.
- The margin is real but not huge.
- QNX's clock runs 0.2 to 2.4% fast compared with Linux's. That's normal for a virtual machine, and both sides use their own clock.

---

## Watchdog driver (`/dev/wdt0`): PASSED on QNX

**What it is:** the QNX program that owns the watchdog chip. Only one trusted program (the kicker) may open it.

**Tests on QNX, 11 steps, pass rules fixed before the run:**

| Step | What happened |
|---|---|
| Kicks keep it quiet | 50 kicks in 5 s: no reboot (correct) |
| Stop kicking | QEMU's watchdog alarm came **993.9 ms** after arming (allowed: 800 to 1300 ms) |
| Kill the driver right after arming | It still fired, at **1002.0 ms**: a crashed driver doesn't switch off the safety net (on purpose) |
| After the reboot, "why did we restart?" | **WATCHDOG (0x1200)**, read by the driver |
| A normal user tries to open `/dev/wdt0` | Refused (EACCES) |
| Wrong settings, log lines, and the rest | All correct |

Full record: `results/wdt-qemu.json`. "QEMU/KVM nested in WSL2", one run, comparisons only.

**Before QNX:** 453 checks on the PC, and 10 deliberate breakages of the driver's logic, all caught. Claude found nothing to fix in this one.

---

## Shared-memory driver (`/dev/tether0`): PASSED on QNX

**What it is:** the QNX side of the link to the simulator. Every 1 ms it checks for a new message from the simulator. The flight controller asks the driver for the latest message and hands its motor commands back to it, so the flight controller itself never needs dangerous memory permissions.

**The two bugs Claude's review found (both fixed before QNX):**
1. **Restarting the simulator would have frozen the flight controller for about 50 seconds.** The simulator numbers its messages from 1 again after a restart, and the driver waited for a number higher than the last one it had seen. In the demo, the watchdog would then have rebooted QNX for no good reason. Now "any different message" counts as new.
2. **A log line of exactly 512 characters was silently cut short.** It's now refused with an error instead of producing a broken log line.

**Breaking it on purpose:** in the first round, 10 of 47 deliberate breakages slipped past the tests. Gemini added 11 tests, and now all 50 breakages are caught (376 checks).

**Tests on QNX, 11 steps, pass rules fixed before the run:**

| Check | Limit | Result |
|---|---|---|
| Messages missed in 60 s at 500 per second | at most 1% | ✅ 0.047% |
| Answers per second | at least 495 | ✅ 499.8 |
| Round trip (p99) | under 10 ms | ✅ 2.31 ms |

Going through the driver costs almost nothing compared with the bare test loop (2.14 ms vs 2.31 ms).

**The other steps:**
- **Simulator restarted mid-run:** the simulator was down for 1027 ms, and the longest gap between answers was 1119 ms. The flight controller is back about 0.1 s after the simulator. This is the bug-1 fix, proven on QNX.
- **Safe-state request flag** reaches the simulator, and clears again.
- **QNX's event log survives a driver restart.** That matters because after a watchdog reboot, the events from just before the crash are still there to read.
- **A normal user is refused.**
- **8 programs can wait at once.** A 9th is told "busy", and killed waiters are cleaned up.
- **If the driver dies,** a waiting program gets an error within 13 ms instead of hanging.
- **System log lines** are correct.

Full record: `results/devp-qemu.json`. "QEMU/KVM nested in WSL2", one run, comparisons only.

---

## The watchdog finding (ENV-06), pinned down

- **Every QNX "write a PCI setting" call** for normal drivers (`pci_device_cfg_wr8/16/32`) reaches the device as a 4-byte write, even the 1-byte and 2-byte versions.
- **The only call that might write the exact size** is meant for parts of QNX's own PCI service, and a normal driver can't even link against it.
- **So our drivers keep the proven fix:** writing directly into the chip's small memory window with the exact size.
- **The codelab wording** follows your rule: "QEMU's i6300esb model only accepts exact-width config writes; this path widened them." It is never called a QNX bug.

---

## Who did what

| Who | What |
|---|---|
| **Claude Code (this session, manager)** | Wrote the specs for both drivers; reviewed every line; broke the code on purpose 60 times to check that the tests catch it; found the two bugs; wrote the QNX test plans and their pass rules; checked every QNX result file; recorded your decisions and the re-plan; wrote this report |
| **Claude Code (the WSL2 session, Sonnet)** | Reran timing test (b) and proved the "slipping out of step" explanation; pinned down the watchdog finding; built and ran both drivers on QNX in QEMU with scripted 11-step tests |
| **Gemini (Antigravity)** | Wrote both drivers, both command-line tools and the driver tests from Claude's specs; then fixed the two bugs and added the missing tests |

---

## Stage and progress against the plan

| Plan stage | Status now | Done (was) |
|---|---|---|
| 1. Environment: Linux, QEMU, QNX SDP, image, probe | Done | ~100% (100%) |
| 2. **Kill test** (feasibility gate) | **Closed: GO** at 500 per second, with polling | ~100% (85%) |
| 3. Watchdog driver + codelab draft | **Driver done and passed on QNX**; codelab draft not written yet | ~85% (40%) |
| 4. Shared-memory driver + host bridge | **Driver done and passed on QNX**. Host side still needs two small pieces: sending at 500 per second, and reading QNX's event log | ~90% (55%) |
| 5. Drone sim + QNX controller + dashboard | Sim and dashboard done; **the controller still runs only on the PC, not on QNX yet** | ~60% (60%) |
| 6. Safety layers: kicker, HAM, fault injection, safe descent | Host side done; kicker and fault injector not started | ~40% (40%) |
| 7. Evidence: fault campaign, latency, safety page, judge mode | First real numbers from both drivers on QNX | ~20% (15%) |
| 8. Video, README, codelab PR, Devpost | Recording tool done | ~10% (10%) |

**How ~50% was estimated:** same method as before. Each stage is weighted by the plan's own hour estimates (about 108 hours in all), and about 54 hours of that now counts as done. The two drivers are big stages, which is why the number jumped.

**The honest part:** the second half is where everything has to work together:
- the flight controller on QNX;
- the kicker that only kicks while the controller is healthy, plus the HAM restart setup;
- the full scripted demo three times in a row (fly, crash, hang, stall, watchdog bite, safe descent, reboot, "last reset: WATCHDOG", fly again).

**What helps:**
- The two drivers it all sits on are now proven on QNX.
- The host side (simulator, safe landing, dashboard, video tool) is done.
- The flight controller's control logic already works in the simulator; it now has to be ported to QNX.

---

## Tests and size

- **All host tests pass** (run again for this report, on Windows): **894 C checks** (65 at report 3) and **59 Python tests** (53 at report 3).
- **On QNX:** watchdog driver 11 of 11 steps, shared-memory driver 11 of 11 steps, timing test (b) passed at 500 per second.
- **Deliberate breakages caught:** 60 of 60 in the two drivers (10 + 50). The README will call these "negative controls".
- **Size:** 47 commits, 127 files (98 at report 3). Since report 3: 44 files changed, about 8,800 lines added.

## Notes worth knowing

- **One open item:** on the first test run for this report, the simulator tests stopped with a failure. In 8 more runs (1 full run and 7 runs of those tests alone) they all passed. I couldn't see which test it was, because that run's output was filtered. It's probably a timing test on a busy PC. I'm watching for it.
- **Every timing number is a virtual-machine number,** labelled "QEMU/KVM nested in WSL2". They're for comparisons, not precision claims.
- **The watchdog lock bit is never set,** so the watchdog can always be turned off without a reboot during development.
- **QNX's event log** reaches the simulator's PC side, but the PC-side reader that turns it into log lines and dashboard entries isn't written yet. It's a small piece of the next step.

## Waiting on you

1. **Go-ahead for the next step:** the flight controller on QNX (next in your approved order).
2. **Later, on the day the repo goes public:** your confirmation for the history clean-up (it needs a force-push).

## Next

1. The two small host-side pieces: the simulator sends at 500 per second, and QNX's event log gets read into the log file and the dashboard.
2. **The flight controller on QNX** (`flightctl`): waits for each new message from the driver, computes, and sends the motor commands. It runs as a real-time thread with a CPU budget, and it gives up its permissions after start-up.
3. Then the kicker and HAM, and then the full scripted demo for the end-to-end gate.
