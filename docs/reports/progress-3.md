# TETHER progress report 3

Written by Claude Code. It covers everything since progress report 2 and gives the overall status. Sources: git history, the results files in `results/`, the kill-test gate file in `docs/gates/`, `docs/decisions.md`, and a fresh run of all host tests for this report.

## Good or bad? The short answer

- **Good, and the most important part:** the hardware watchdog works on real QNX inside QEMU. A QNX program armed it, stopped kicking it, and it rebooted the machine about 1 second later. After the reboot QNX could read "the last reset was the watchdog". That's the heart of TETHER, and it's proven.
- **Good:** Linux now runs inside Windows (WSL2), so nobody had to open the laptop. QNX SDP 8.0.6 is installed, our QNX image boots, and QNX sees both of our devices.
- **A problem:** the test that passes messages 1,000 times per second between the simulator and QNX missed too many messages, so the gate rule says NO-GO. It looks like a timing mismatch, not a broken connection. The plan already has a backup: run at 500 times per second. **This needs your decision.**
- **Behind schedule:** by the plan's calendar the two QNX drivers should be finished by now. They haven't started yet, because QNX only arrived recently.
- **How far:** about **40% of the plan's total work** (about 30% at report 2). For the first time, some of that work has **actually run on QNX**.

---

## What happened since report 2, in order

1. **Dashboard** built by Gemini, reviewed and tested by Claude.
2. **Demo video tool** built by Gemini, reviewed and tested by Claude. It records the drone and the dashboard at the same moment and makes one combined clip.
3. **Linux moved into Windows (WSL2).** The second-SSD plan was dropped. KVM works inside WSL2 (one virtual machine inside another), so QEMU runs at full speed and no hardware change was needed.
4. **QNX SDP 8.0.6 installed** in WSL, plus the HAM add-on (QNX's "restart crashed programs" service). No QNX files or licence are in the repo.
5. **QNX image built and booted** on the q35 machine type in about 20 seconds. The boot check passed 5 of 5: QNX sees the watchdog and the shared-memory device, and it reads bytes the host wrote into shared memory.
6. **Kill test (a), the watchdog: PASSED** twice, after one important fix (below).
7. **Kill test (b), the 1,000-per-second exchange: FAILED** in both runs.
8. **Your approvals recorded:** the (b) pass limits, the extra disk controller, skipping (c), closing the gate now, and the WSL2 wording in `CLAUDE.md` and the plan.

---

## Kill test (a): the watchdog. PASSED

**What it checks:** can a QNX program control QEMU's watchdog chip for real, and does the chip really reboot the machine when it isn't kicked?

| Step | What happened |
|---|---|
| Arm the watchdog and keep kicking it for 5 s | No reboot (correct) |
| Arm it and stop kicking | QEMU's `WATCHDOG` alarm came **999.8 ms** later |
| The reboot | The machine reset **6.5 ms** after the alarm; QNX was back up **20.3 s** later |
| After the reboot, ask "why did we restart?" | **0x1200 = watchdog**, exactly as QEMU's source code says |
| Clear that flag | Back to "normal" |

All 10 checks passed. Full record: `results/killtest-a.json`. All timings are "QEMU/KVM nested in WSL2", one run each, comparisons only.

### The important finding on the way (ENV-06)

The first try failed: the watchdog never fired. The cause was hidden inside QNX:

- The watchdog chip only accepts some settings when they are written in exact sizes (2 bytes for one setting, 1 byte for another).
- QNX's PCI service quietly turns every small write into a 4-byte write. The chip ignored them, so it was never really switched on.
- **The fix:** write those two settings directly into the chip's own small memory window (ECAM), with the exact size. After that, it worked.

**Why it matters:** the real watchdog driver (`wdt-i6300esb`) must do the same thing. This is exactly the kind of real low-level finding judges like, and it belongs in the codelab.

---

## Kill test (b): 1,000 messages per second. FAILED

**What it checks:** can the simulator (on Linux) and QNX swap a message every 1 ms through shared memory, without QNX missing messages?

| Check | Pass limit | Normal priority | Real-time priority 50 |
|---|---|---|---|
| Messages QNX missed | at most 1% | ❌ 57% | ❌ 7.2% |
| Answers per second | at least 990 | ❌ 637 | ❌ 934 |
| Round-trip time (p99) | under 5 ms | ✅ 1.3 ms | ✅ 1.3 ms |
| QNX waking up late (p99) | under 1 ms | ❌ 1.41 ms | ✅ 0.86 ms |

Two 60-second runs. QNX's clock ticks once every 1 ms. Full record: `results/killtest-b.json`. "QEMU/KVM nested in WSL2", comparisons only. Nobody changed a limit after seeing the numbers.

### What went wrong, in plain words

Think of a mailbox:

- The simulator drops a new letter into the mailbox every 1 ms.
- QNX checks the mailbox every 1 ms. But QNX's internal clock only ticks once per millisecond, so sometimes it checks a little late.
- Then it checks twice close together: it reads the same letter twice and skips the next one.

**No letters are lost. The two sides check at the same speed and keep slipping out of step.**

**The evidence:** the number of missed letters almost exactly matches the number of times QNX read the same letter twice: 21,812 vs 21,902 at normal priority, and 3,989 vs 4,353 at real-time priority. QNX also kept its own beat perfectly: exactly 60,000 checks in 60 seconds. This explanation fits the data, but it hasn't been proven by a second test yet.

**What works:** the shared memory itself. Tens of thousands of messages went each way, and the round trip was fast (1.3 ms).

---

## What happens now: your decision

| Option | What it means | My view |
|---|---|---|
| **1. Rerun (b) at 500 Hz** (one message every 2 ms) at real-time priority | QNX's lateness (under 1 ms) then fits inside the 2 ms gap. This is already the plan's written backup ("run a 500 Hz loop and say so"). Both test programs support it, and it takes about 15 minutes | **Recommended.** 500 Hz is a normal speed for drone control, and we say so openly in the README |
| 2. Keep 1,000 Hz with a faster QNX clock | Needs a change to the QNX image. It may still miss messages, because Linux has its own timing wobble | Possible, riskier |
| 3. Switch to the RadGuard-RT fallback | The plan's NO-GO path. It throws away the driver groundwork and the watchdog result | Not recommended |

**Pass limits for option 1, fixed before the run so it stays honest:**
- at most 1% missed;
- at least 495 answers per second;
- round trip p99 under 10 ms;
- waking-up lateness p99 under 2 ms.

Only the real-time run counts, because the real flight controller never runs at normal priority. The normal-priority run is still recorded.

**Also decided (with your approval):**
- **Test (c) is skipped.** (c) was the optional "doorbell" interrupt. It needs a tool Ubuntu doesn't ship, and the plan says not to fight it. Polling gives the same demo.
- **The extra disk controller (PIIX3 IDE) is approved.** The QNX image only finds its disk with it.

---

## Who did what

| Who | What |
|---|---|
| **Claude Code (this session, manager)** | Specs for the dashboard and the video tool; reviewed Gemini's code; broke it on purpose to check that the tests catch the breakage; set the kill-test pass limits for you to approve; checked every result file myself; applied the WSL2 wording; wrote this report |
| **Claude Code (the WSL2 session, Sonnet)** | Set up WSL2 with KVM, installed QNX SDP 8.0.6 and the HAM add-on, built and booted the QNX image, ran kill tests (a) and (b), and found the ECAM problem (ENV-06) |
| **Gemini (Antigravity)** | Wrote the dashboard and the video tool from Claude's specs, then fixed what Claude's reviews found |

**Problems Claude's reviews caught in Gemini's work, all fixed:**
- **Dashboard:** a failed read showed up as a fake "motor at zero" spike. It's now drawn as a gap, and the failures are counted.
- **Dashboard:** closing a browser tab printed error noise in the dashboard's log. It's now ignored quietly.
- **Video:** recording failed with "screencast already active". There was a duplicate start; it's removed.
- **Video:** black sky, the drone off-centre, frames cut off at the edge, and a low frame rate. All fixed, and the camera position was tuned.
- **Tests:** one test sometimes failed on a busy machine (it now runs longer), and one test helper was missing a setting. Both fixed.

---

## Stage and progress against the plan

| Plan stage | Status now | Done (was) |
|---|---|---|
| 1. Environment: Linux, QEMU, QNX SDP, image, probe | **Done.** WSL2 + KVM, QEMU 8.2.2, SDP 8.0.6, the image boots, the boot check passes | ~100% (50%) |
| 2. **Kill test** (feasibility gate) | (a) passed, (b) failed, (c) skipped; **waiting on your decision** | ~85% (40%) |
| 3. Watchdog driver + codelab draft | The arming recipe is **proven on real QNX** (including the ECAM fix); the driver itself is not started | ~40% (30%) |
| 4. Shared-memory driver + host bridge | Host bridge done; QNX **reads and writes shared memory for real**; the driver itself is not started | ~55% (50%) |
| 5. Drone sim + QNX controller + dashboard | Sim and **dashboard done**; the controller has run only in the simulator, not on QNX yet | ~60% (45%) |
| 6. Safety layers: kicker, HAM, fault injection, safe descent | Host side done; HAM installed and links; kicker and fault injector not started | ~40% (35%) |
| 7. Evidence: fault campaign, latency, safety page, judge mode | FTTI done; **first real watchdog timings** (1.0 s bite, 6.5 ms reset, 20 s reboot) | ~15% (10%) |
| 8. Video, README, codelab PR, Devpost | **Recording tool done** (synced drone + dashboard clip) | ~10% (0%) |

**How ~40% was estimated:** the same method as before. Each stage is weighted by the plan's own hour estimates (about 108 hours in all), and about 45 hours of that counts as done.

**The honest part:** most of what's left is QNX code, and that's the hardest and riskiest part:
- the two drivers;
- the flight controller on QNX;
- the kicker and the HAM setup.

By the plan's calendar, stages 3 and 4 should already be finished and stage 5 is due now. The next gate needs the **full demo running on QNX three times in a row**, so the schedule is tight. A short re-plan comes right after your decision on (b).

**What helps:**
- The whole host side (simulator, safety logic, safe landing, bridge, dashboard, video tool) is done and tested, and it doesn't care whether the controller is Python or QNX.
- **The watchdog driver doesn't depend on the (b) result** (unless you choose RadGuard-RT), so it can start right away.

---

## Tests and size

- **All host tests pass** (run again for this report, on Windows): **65 C checks and 53 Python tests**. That covers the watchdog register layer, QMP, the bridge, the dashboard, the kill-test tools, the simulator, FTTI and the video tool.
- **On QNX:** the boot check passed 5 of 5, kill test (a) passed 10 of 10 checks, and kill test (b) passed 3 of its 8 checks.
- **Size:** 31 commits before this report, 98 files, about 15,300 lines of code and scripts, and about 2,100 lines of docs.

## Notes worth knowing

- **Every timing number is a virtual-machine number,** labelled "QEMU/KVM nested in WSL2". It's for comparisons, not a precision claim.
- **The watchdog's settings can't be read back** in QEMU (the model doesn't store them), so the proof that it was armed is QEMU's own alarm event, not a status read.
- **After a watchdog bite, QEMU reports two reset events** about 5 ms apart. QNX starts normally, so this was not investigated.
- **The watchdog lock bit is never set during development.** Once it's set, the watchdog can't be turned off until the next reboot.

## Waiting on you

1. **Kill test (b):** rerun at 500 Hz (recommended), a faster QNX clock, or RadGuard-RT.
2. **Whenever convenient:** make the repo public? Should the full plan file stay in it?
3. **Before the repo goes public:** one note in `docs/decisions.md` (ENV-02) mentions a personal family detail about why the laptop can't be opened. It should be reworded first.

## Next

1. Your decision on (b). If it's the 500 Hz rerun, it takes about 15 minutes, with the limits above.
2. A short re-plan for the remaining work, in priority order:
   1. watchdog driver;
   2. shared-memory driver;
   3. the controller on QNX;
   4. kicker + HAM;
   5. the full scripted demo.
3. Start the watchdog driver (`wdt-i6300esb`), using the proven ECAM recipe.
