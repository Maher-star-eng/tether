# TETHER progress report 6

Written by Claude Code. It covers everything since progress report 5 and gives the overall status.

Sources:
- the git history;
- `results/fc-sched-proof.json`;
- `docs/decisions.md` (SCHED-06, FC-02a, FC-03, ESC-04, KH-01, HANG-01, THRESH-02);
- the WSL2 session's run reports;
- a fresh run of every host test and of the deliberate breakages, done for this report.

## Good or bad? The short answer

- **Good:** the controller's scheduling fault is **found and fixed**. Its real-time thread no longer drops to its fallback priority (10.9% of passes before, **0% after**).
- **Good:** the **kicker is written** and checked on the PC. It is the separate process that kicks the hardware watchdog only while the controller is healthy, and kills a hung controller (your decision 1, option A).
- **Good:** the controller now sets up **HAM restarts**, and the PC-side ESC model can now **land the drone by itself** if QNX goes quiet for 300 ms.
- **Explained, not fixed:** the controller's hover test (step 4) still misses its 1% limit. The data shows the rule counts 1 ms timing jitter, not lost frames. Real lost frames are 0.15–0.17%. **Changing the rule needs your decision (FC-02a).**
- **Not yet proven:** none of the new kicker, HAM or ESC code has **run on QNX**. That's the next step (test plan KH-01, rules already written).
- **How far:** about **65% of the plan's total work** (about 60% at report 5).

---

## What happened since report 5, in order

1. **Your decisions recorded** (HANG-01, THRESH-02, CODELAB-03, SCHED-06, SCHED-07, EVID-02). The gate's fallback plan now also includes the video, the Devpost submission and the codelab PR.
2. **The scheduling proof:** four QNX runs, pass rules fixed before they ran. The guess from report 5 was right (details below).
3. **The kicker:** a pure state machine (tested on the PC) plus its QNX program, written by Gemini from Claude's spec and reviewed by Claude.
4. **Step 4 explained:** a per-step trace of the simulator and a tool that sorts every "missed" step by its cause.
5. **The controller updated for the kicker and HAM (FC-03):**
   - it introduces itself to the kicker before sending heartbeats;
   - HAM restarts it when it dies;
   - HAM kills it if its 1 s heartbeat stops.
6. **The ESC model updated (ESC-04):** it lands the drone on its own after 300 ms without fresh commands, and a recovered controller can take back control in the air.
7. **The kicker + HAM test plan for QNX (KH-01)** written, pass rules fixed before the run.

---

## The scheduling fault: FIXED

**What was wrong:**
- QNX "sporadic" scheduling refills a thread's CPU budget in pieces.
- Each time the thread waits, one refill is booked.
- Only 4 refills could be pending at once.
- At 500 Hz the controller waits at least twice per step, so it sometimes used up all 4. QNX then ran it at its fallback priority 10.

**The proof:** four runs, rules fixed before they ran. All four rules held, so the cause is confirmed.

| Run | Setting | Time at low priority | Thread priority seen |
|---|---|---|---|
| P1 | 4 refills (old default) | 10.9% | 10 (fallback) |
| P2 | **32 refills** | **0%** | **40** |
| P3 | 4 refills, 3× the CPU budget | 11.7% | 40 (luck of the snapshot) |
| P4 | Plain fixed priority (no sporadic) | 0% | 40 |

- The thread uses about 1% of the CPU (p99), so the budget never ran out. Only the refill count did.
- **Fix:** 32 refills is now the default.
- One run each, "QEMU/KVM nested in WSL2".

---

## Step 4 (hover): why it still fails

**The surprise:** step 4 failed in all four runs, even with plain fixed priority. So the late commands had a second cause, not the scheduler.

**What the trace showed** (one rerun each of P2 and P4):

| | P2 (32 refills) | P4 (fixed priority) |
|---|---|---|
| Steps the ESC counts as "missed" (command 2 ms or more old) | 1.01% | 2.23% |
| …of which only one host step (1 ms) late | 84% | 94% |
| Steps with a command 3 ms or more old | 0.16% | 0.14% |
| Frames never answered at all | 0.17% | 0.15% |
| Real guest pauses (5 steps or more) | 7, of 10–17 ms | 5, of 5–22 ms |
| VM stalls over 100 ms | none | none |

**Two causes, neither the scheduler:**
1. **Timing jitter (most of it):** QNX checks for new frames on its own 1 ms tick, and the PC simulator steps on its own 1 ms clock. The two drift against each other, so a command sometimes arrives just after the step that would have used it. It's used 1 ms later.
2. **A few real guest pauses** of 10–22 ms per 45 s run. Cause not found yet. Some are 10.0 s apart, others aren't evenly spaced. *(Correction: I earlier said they come almost exactly every 10 s. That was wrong.)* They're far below the 300 ms limits of the kicker and the ESC.

**The rule problem:** Claude wrote step 4's rule as "missed steps ≤ 1%" using the ESC's 2 ms count. That counts a command 1 ms late as missed, which isn't what the rule was meant to measure (lost frames).

**The proposal (FC-02a), waiting for you:** step 4 passes when frames never answered ≤ 1% and steps with a command 3 ms or more old ≤ 1%. The ESC's 2 ms count is still reported, without a limit. Both reruns would pass. It's your call because it changes a rule after the results were seen.

---

## The kicker: written, tested on the PC

**What it does:**
- It **opens the watchdog alone.** Only its user can open `/dev/wdt0`.
- It **kicks every 50 ms**, but only while the controller's heartbeat is fresh and its CPU budget isn't blown.
- **On a hang** (no heartbeat for 300 ms) or an **overrun**, it raises the "safe state" flag for the PC side at once, kills the controller, and keeps kicking through a **grace window** while HAM restarts it.
- **When the new controller is healthy** for 100 ms, it clears the flag.
- **If restarts keep failing** (more than 3 in 10 s) or the grace window runs out, it **stops kicking**. The hardware watchdog then bites and resets the VM.
- It gives up every permission it doesn't need after start-up, and checks that it did.

**Checks:**
- 450 checks on the PC.
- **26 deliberate breakages, all caught** (rerun for this report).
- It builds with QNX's compiler.

**Provisional numbers (THRESH-02):** the grace window is set after the QNX run, from the measured restart time (p99 + 129 ms).

---

## The controller and the ESC model: updated

**Controller (FC-03):**
- It introduces itself to the kicker on every new connection, so the kicker knows which process to watch.
- **HAM set-up:**
  - when the controller dies, HAM restarts it;
  - when its 1 s heartbeat stops, HAM kills it (and the death rule then restarts it). This is the backstop behind the kicker.
- A HAM failure no longer stops the controller, because the kicker is the main hang path.
- 277 checks on the PC; it builds with QNX's compiler.

**ESC model on the PC (ESC-04):**
- **Its own timeout:** if fresh commands stop for 300 ms, it starts the safe descent itself, without waiting for QNX. The limit is refused at 0.5 s or more.
- **Hand-back in the air:** after a safe state the controller asked for, or one caused by the timeout, a recovered controller takes back control once it has sent 100 good commands in a row, the flag is clear, and the drone is tilted under 20°.
- **After a watchdog bite:** no hand-back in the air. The drone lands first, as before.
- 4 new end-to-end tests; **12 deliberate breakages, all caught** (rerun for this report).

---

## Next on QNX: the KH-01 test (rules fixed, not run yet)

| # | What it checks |
|---|---|
| 1 | Start-up: least privilege, boot cause, HAM set-up, kicker connection, watchdog armed |
| 2 | 20 s of steady flight with no false alarms |
| 3 | 3 crashes → HAM restarts the controller each time, no watchdog bite |
| 4 | 3 hangs → the kicker kills it, the ESC lands safely, the controller restarts and takes back control in the air |
| 5 | An overrun → kill, restart, recovery |
| 6 | HAM's 1 s backstop alone catches a hang |
| 7 | Too many restarts → the kicker stops, the watchdog bites, the VM resets, "last reset: WATCHDOG" |
| 8 | The controller is refused the watchdog |

**It also measures:**
- the restart time (which sets the grace window);
- the number of hangs that turned into a bite (target 0, HANG-01 (e)).

**Probably found on the way:** where `slay` lives in the image, and how a restarted controller re-attaches to HAM.

---

## Who did what

| Who | What |
|---|---|
| **Claude Code (this session, manager)** | Specs for the kicker, FC-03 and ESC-04; the scheduling proof plan and the step-4 analysis rules; reviewed every line; 38 new deliberate breakages; the KH-01 test plan; recorded your decisions; this report |
| **Claude Code (the WSL2 session)** | Ran the four scheduling proof runs and the two traced reruns on QNX; added the runner options and the missed-frames tool |
| **Gemini (Antigravity)** | Wrote the kicker, the FC-03 controller changes and the ESC-04 changes, with their tests, from Claude's specs |

---

## Stage and progress against the plan

| Plan stage | Status now | Done (was) |
|---|---|---|
| 1. Environment | Done | ~100% (100%) |
| 2. Kill test | Closed: GO | ~100% (100%) |
| 3. Watchdog driver + codelab draft | Driver 20 of 20; the driver change for the codelab is planned after the gate | ~95% (95%) |
| 4. Shared-memory driver + host bridge | Done | ~100% (100%) |
| 5. Drone sim + QNX controller + dashboard | Scheduling fixed; step 4 explained, waiting on FC-02a; 11-step rerun to do | ~85% (80%) |
| 6. Safety layers: kicker, HAM, fault injection, safe descent | Kicker, HAM set-up and ESC timeout written and tested on the PC; **not run on QNX yet** | ~65% (45%) |
| 7. Evidence: fault campaign, latency, safety page, judge mode | Unchanged | ~30% (30%) |
| 8. Video, README, codelab PR, Devpost | Unchanged | ~10% (10%) |

**How ~65% was estimated:** same method as before. Each stage is weighted by the plan's hour estimates (about 108 hours in all).

**What's left, in hours (Claude's estimates):**

| Before the end-to-end gate | Hours |
|---|---|
| Image with the kicker; KH-01 on QNX, with fixes found on the way | 4–6 |
| Rerun all 11 controller steps | 2–3 |
| PC-side fault script + the scripted demo, 3 times in a row | 8–10 |
| **Total** | **about 14–19** (20–25 at report 5) |

| After the gate | Hours |
|---|---|
| Codelab driver change + 20 unattended runs | 2–3 |
| Fault campaign (1,000 faults) | 3, plus overnight runs |
| `tether-latency`, safety page, judge mode, README | about 7 |
| Codelab final + PR | 1–2 |
| Video | 3–4 |
| Devpost and submission | 2 |
| 30-minute fault-free flight, history clean-up | about 2 |
| **Total** | **about 17–23** |

The SOFIE predictor (4–5 h) is only built if the gate passes on its first day, and isn't counted.

**The honest part:** the gate is still tight. The riskiest piece is KH-01, because it's the first time the kicker, HAM and the controller run together on QNX. If the gate fails on its last allowed day, the fallback applies: a 200-fault campaign, judge mode, the README, the video, the Devpost submission and the codelab PR.

---

## Tests and size

- **All host tests pass** (run again for this report, on Windows):
  - **1,621 C checks** (1,143 at report 5);
  - **88 Python tests** (76 at report 5).
- **On QNX:**
  - watchdog driver: 20 of 20 runs;
  - shared-memory driver: 20 of 20 runs;
  - controller: scheduling proof CONFIRMED; the 11-step rerun not done yet;
  - kicker and HAM: not run yet.
- **Deliberate breakages caught:** **146 of 146**: 10 + 50 + 48 (drivers and controller) + 26 (kicker) + 12 (ESC timeout and hand-back).
- **Size:** 72 commits (61 at report 5), 197 files (186 at report 5).

## Notes worth knowing

- **Every timing number is a virtual-machine number,** labelled "QEMU/KVM nested in WSL2". They're for comparisons, not precision claims.
- **Every VM stall over 100 ms is flagged, never left out** (EVID-02). None appeared in the scheduling runs.
- **The watchdog lock bit is never set,** and the kicker never turns the watchdog off once it's armed.
- **HAM's 1 s minimum heartbeat** goes in the README's "what we learned".
- **Keep the PC awake during long runs:** plugged in, lid open, sleep set to "never".

## Waiting on you

1. **FC-02a:** should step 4 pass on lost frames (never answered ≤ 1% and 3 ms or more late ≤ 1%) instead of counting 1 ms jitter? **This decides whether the 11-step rerun can pass.**
2. **Later, on the day the repo goes public:** your confirmation for the history clean-up (it needs a force-push; a backup bundle comes first).

## Next

1. **The WSL2 session builds an image with the kicker and runs KH-01** on QNX. This doesn't need your answer.
2. **Set the grace window** from the measured restart time.
3. **Rerun all 11 controller steps**, using the step-4 rule you choose.
4. **The PC-side fault script and the scripted demo:** fly, crash, hang, stall, watchdog bite, safe landing, reboot, "last reset: WATCHDOG", fly again. Three times in a row for the gate.
