# TETHER progress report 5

Written by Claude Code. It covers everything since progress report 4 and gives the overall status. Sources: git history, the results files in `results/` (mainly `results/fc-qemu.json`), `docs/decisions.md`, the WSL2 session's run report, and a fresh run of all host tests for this report.

## Good or bad? The short answer

- **Good:** both drivers are now proven **20 times in a row each** on QNX, unattended (20 of 20 each). They are no longer "passed once".
- **Good:** the flight controller (`flightctl`) is written, tested on the PC, and **flies on QNX**: it held a hover 7 mm from its target.
- **Good:** the least-privilege proof already works on QNX. The controller drops its permissions, and a check shows it is refused the hardware (EPERM) and the watchdog (EACCES).
- **Bad:** the controller's first full QNX test passed **only 3 of 11 steps**. Its commands were late too often, and its real-time thread was caught running at its low fallback priority. Not diagnosed yet.
- **A design problem found:** QNX's HAM can't check a heartbeat more often than **once a second**. The plan assumed 50 ms. One of your decisions settles how a hung controller gets caught instead.
- **Behind:** nothing new has landed since that first controller run. The next steps are waiting on your two decisions, and the end-to-end gate is two days away.
- **How far:** about **60% of the plan's total work** (about 50% at report 4).

---

## What happened since report 4, in order

1. **Your decisions recorded:** go for the controller on QNX; never filter test output; the clock rule (QNX-to-PC timings measured on one clock); thresholds that survive virtual-machine pauses; 20 unattended runs per driver; the codelab hook.
2. **The two missing host pieces done:** the simulator now sends 500 messages per second, and QNX's event log is read into the PC-side log file and the dashboard.
3. **The flaky simulator test closed:** it passed 100 of 100 runs alone and 25 of 25 full-suite runs. The one failure happened while a file that test loads was being rewritten. New rule: no test loop runs while an agent is editing files the tests load.
4. **Both driver test suites run 20 times each, unattended:** watchdog driver 20 of 20, shared-memory driver 20 of 20.
5. **Codelab first draft written:** "Why your QNX watchdog never fires", in the qnx/codelabs format.
6. **The flight controller (`flightctl`) and a fault sender (`seu-inject`)** written by Gemini from Claude's specs, then reviewed and broken on purpose by Claude.
7. **The first `flightctl` run on QNX:** 3 of 11 steps (details below). The WSL2 session also found that the QNX image lacked HAM's library, and added it.

---

## Both drivers, 20 times each: PASSED

| Driver | Runs | Result |
|---|---|---|
| Watchdog (`/dev/wdt0`) | 20 unattended | ✅ 20 of 20 |
| Shared memory (`/dev/tether0`) | 20 unattended | ✅ 20 of 20 |

**What the 20 runs also showed:** the virtual machine sometimes pauses.
- The longest gaps between answers were 86, 125, 126 and 129 ms.
- In the worst runs, the PC-side sender was late too, so the **whole WSL2 virtual machine** had stalled, not just QNX.
- These runs overlapped times when Windows was going into standby.

**Why it matters:** the kicker and HAM limits must not treat such a pause as a fault. That's your decision 5, and the numbers are written down in `docs/decisions.md` (THRESH-01).

"QEMU/KVM nested in WSL2", comparisons only.

---

## The flight controller (`flightctl`)

**What it is:** the QNX program that flies the drone.
1. It waits for each new message from the shared-memory driver and computes the motor commands.
2. It sends them back, with a heartbeat for the kicker.
3. It runs as a real-time thread with a CPU budget (QNX "sporadic" scheduling).
4. It gives up its permissions after start-up.
5. It takes fault requests (crash, hang, overrun, bit flip) on a separate thread.

**Before QNX:**
- **249 checks pass on the PC.**
- **48 deliberate breakages** of its logic, all caught. One slipped through in the first round, so Claude added a test that flips every bit of the controller's settings.
- It builds with QNX's own compiler on the first try.

**`seu-inject`:** a small QNX tool that sends one fault to the controller and prints one log line with the answer. The "real space radiation rate" schedule mode is not written yet.

### First run on QNX: 3 of 11 steps

Pass rules fixed before the run (`docs/decisions.md` FC-02).

| Step | What it checks | Result |
|---|---|---|
| 1 | Bad options are refused | ✅ |
| 2 | Start-up and least privilege | ✅ runs as a normal user; refused the hardware (EPERM) and `/dev/wdt0` (EACCES) |
| 3 | Negative control: run it as root, the self-check must fail | ✅ it fails, as it should |
| 4 | Hover from QNX | ❌ **one rule missed** (below) |
| 5 | Scheduling | ❌ control thread seen at **priority 10** (its fallback), not 40 |
| 6–11 | Wrong fault requests, overrun, bit flip, crash, hang, restart | not run (the test stops after a failure) |

**Step 4 in detail:**

| Check | Result |
|---|---|
| Final position within 0.10 m | ✅ 7 mm |
| Final tilt under 5° | ✅ |
| Unsafe motor commands | ✅ none |
| Safe-landing takeovers | ✅ none |
| CPU budget blown | ✅ never |
| **Missed steps: at most 1%** | ❌ **1.63%** |

**So:** it flies well, but too many of its answers arrive late.

**Claude's guess (not proven yet):** both failures have one cause.
- Sporadic scheduling gives the thread a CPU budget that is topped up in pieces, and only a few top-ups can be pending at once (4 here).
- Each control step waits two or more times (for the next message, then to hand back the commands), and every wait uses up one of those top-ups.
- When they run out, QNX drops the thread to its fallback priority 10, where other work can delay it.

**The fix to try:**
1. Allow more top-ups.
2. Or give the thread a bigger budget.
3. Or compare against plain fixed-priority scheduling.

Then rerun all 11 steps.

---

## The HAM finding: no heartbeat faster than once a second

- **The fact:** QNX's HAM refuses heartbeat periods under 1 s (`HAMHBEATMIN` in the SDP's `ha/ham.h`, recorded as QNX-DOC-06).
- **Why it matters:** the plan had HAM catching a hung controller in about 50 ms. At 1 s, the hardware watchdog (also about 1 s) would bite first. A plain hang would then reboot the whole VM instead of just restarting the controller.
- **Why it can't wait:** a frozen motor command isn't safe. In the simulator, a drone pushed gently just as its commands freeze tilts 53° after 0.5 s and flips by 1 s.

**The options (your decision):**

| Option | How a hang is caught | Hang recovery | Watchdog |
|---|---|---|---|
| **A. The kicker kills it** (Claude's pick) | The kicker sees the heartbeat stop, stops kicking and kills the controller; HAM restarts it at once because it died | about 0.7 s | stays at about 1 s |
| B. HAM's heartbeat only | HAM notices the missed 1 s heartbeat | 1–2 s | must rise to about 3 s |

Option A keeps HAM's 1 s heartbeat as a backstop.

---

## Who did what

| Who | What |
|---|---|
| **Claude Code (this session, manager)** | Specs for the controller and the fault sender; reviewed every line; broke the controller on purpose 48 times; closed the flaky test; found the HAM limit; wrote the controller's QNX test plan and pass rules; recorded your decisions; this report |
| **Claude Code (the WSL2 session)** | Ran both driver suites 20 times each; built the controller's QNX test runner; ran it on QNX; added HAM's library to the image |
| **Gemini (Antigravity)** | Wrote the controller, its tests, the fault sender and the host pieces from Claude's specs |

---

## Stage and progress against the plan

| Plan stage | Status now | Done (was) |
|---|---|---|
| 1. Environment | Done | ~100% (100%) |
| 2. Kill test | Closed: GO | ~100% (100%) |
| 3. Watchdog driver + codelab draft | Driver 20 of 20; codelab draft written, one sentence still open | ~95% (85%) |
| 4. Shared-memory driver + host bridge | Driver 20 of 20; both host pieces done | ~100% (90%) |
| 5. Drone sim + QNX controller + dashboard | **Controller flies on QNX**, but 3 of 11 test steps | ~80% (60%) |
| 6. Safety layers: kicker, HAM, fault injection, safe descent | Fault sender done; **kicker and HAM not started**, waiting on your decision | ~45% (40%) |
| 7. Evidence: fault campaign, latency, safety page, judge mode | 20-run proof of both drivers; least-privilege proof on QNX | ~30% (20%) |
| 8. Video, README, codelab PR, Devpost | Recording tool done | ~10% (10%) |

**How ~60% was estimated:** same method as before. Each stage is weighted by the plan's hour estimates (about 108 hours in all).

**What's left, in hours (Claude's estimates):**

| Before the end-to-end gate | Hours |
|---|---|
| Fix the controller's scheduling, rerun all 11 steps | 4–6 |
| Kicker + HAM setup | 8–10 |
| PC-side fault script + the scripted demo, 3 times in a row | 8–10 |
| **Total** | **about 20–25** |

| After the gate | Hours |
|---|---|
| Fault campaign (1,000 faults) | 3, plus overnight runs |
| `tether-latency`, safety page, judge mode, README | about 7 |
| Codelab final + PR | 1–2 |
| Video | 3–4 |
| Devpost and submission | 2 |
| 30-minute fault-free flight, history clean-up | about 2 |
| **Total** | **about 15–20** |

The SOFIE predictor (4–5 h) is only built if the gate passes on time, and isn't counted.

**The honest part:** 20–25 hours of work before a gate two days away is tight. If the gate fails, the plan's fallback applies: a 200-fault campaign, judge mode and the README, and nothing else.

---

## Tests and size

- **All host tests pass** (run again for this report, on Windows): **1,143 C checks** (894 at report 4) and **76 Python tests** (59 at report 4).
- **On QNX:**
  - watchdog driver: 20 of 20 runs;
  - shared-memory driver: 20 of 20 runs;
  - controller: 3 of 11 steps on its first run.
- **Deliberate breakages caught:** 108 of 108 across the two drivers and the controller (10 + 50 + 48).
- **Size:** 61 commits (47 at report 4), 186 files (127 at report 4).

## Notes worth knowing

- **Every timing number is a virtual-machine number,** labelled "QEMU/KVM nested in WSL2". They're for comparisons, not precision claims.
- **The codelab sentence** says the driver writes only two settings, once at start-up, before giving up its permissions. The driver doesn't do exactly that yet. Either the driver changes to match (Claude's pick: accept only those two settings and drop its hardware permissions after start-up, then rerun its tests) or the sentence is reworded.
- **The watchdog lock bit is never set,** so the watchdog can always be turned off without a reboot during development.
- **Keep the PC awake during long runs:** plugged in, lid open, sleep set to "never".

## Waiting on you

1. **How to catch a hung controller:** A, the kicker kills it (Claude's pick), or B, HAM's heartbeat only. **This blocks the kicker.**
2. **The codelab sentence:** change the driver to match (Claude's pick), or reword the sentence. Needed before the codelab PR.
3. **Later, on the day the repo goes public:** your confirmation for the history clean-up (it needs a force-push).

## Next

1. **Fix the controller's scheduling** (doesn't need your answer): test the "too few top-ups" guess, fix it, rerun all 11 steps on QNX.
2. **The kicker and HAM**, following decision 1.
3. **The PC-side fault script and the scripted demo:** fly, crash, hang, stall, watchdog bite, safe landing, reboot, "last reset: WATCHDOG", fly again. Three times in a row for the gate.
