# GEMINI.md: handoff to Gemini (Antigravity) to finish TETHER

You are taking over from Claude Code, which ran this project as the manager. Maher (the owner) gives you this file when Claude's usage limit runs out. **Read this whole file first, then `CLAUDE.md` (the project brief and the plan's summary), then `docs/TETHER_PLAN.md` (the full A-to-Z plan), then the newest entries in `docs/decisions.md`.** If this file and `CLAUDE.md` disagree, `CLAUDE.md` wins; if `CLAUDE.md` and the plan disagree, stop and ask Maher.

Last updated: 2026-12-13 by Claude. `docs/HANDOFF.md` is older (Dec 2); this file replaces it.

---

## 1. Deadlines
- **Submit on Devpost on Dec 14, 2026.** The official close is **Dec 15, 2:00 PM ET**. Nothing may slip past that.
- If time runs short, cut in this order: SOFIE first, then the latency tool, never the video or the Devpost submission.

## 2. Rules you must keep (from CLAUDE.md and Maher's decisions)
1. **Zero budget** except Maher's Google Ultra credits. Ask Maher before anything that could cost money or bill beyond those credits. Never open billing or payment pages.
2. **Never commit QNX SDP files or the licence**, and never repeat the licence serial. Never put the SDP in CI.
3. **Privacy:** never put Maher's email, the WSL username or absolute home paths (`/home/<user>/...`, `C:\Users\<user>\...`) into the repo, results or messages. Commit with the GitHub noreply address that is already configured (`git config user.email`); don't change it.
4. **Every timing is a VM number.** Label it "QEMU/KVM nested in WSL2" and use it for comparison only. Use one clock per number (CLOCK-01). Flag every VM stall over 100 ms (EVID-02).
5. **Pass rules are written in `docs/decisions.md` before a run.** Changing a rule after seeing results needs Maher. Failures are counted and kept, never retried away or dropped.
6. **Never** set the watchdog LOCK bit. **Never** use QMP `stop` or `SIGSTOP` to make a stall (STALL-01: stalls are made inside QNX with `seu-inject stall`). **Never** make the simulator step on guest commands. Never call anything a "QNX PCI server bug" (say "in our setup the writes arrived as 4-byte writes", ENV-06/CODELAB-01).
7. **No AI that acts on the system.** SOFIE is advisory only: it shows on the dashboard and never actuates. The hardware watchdog alone decides.
8. **No certification claims** (no ISO 26262 / ASIL / DO-178C). No private research method in the repo (the space story uses public LRO/CRaTER rates and a standard threshold detector only).
9. **Don't widen scope** (CLAUDE.md §9 lists what not to add). Ask Maher before installing system packages or adding dependencies.
10. **Ask Maher before anything public or hard to undo:** opening the codelab PR on `qnx/codelabs`, the REPO-01 history clean-up force-push (make a backup bundle first), the Devpost submission, posting anywhere.
11. **The laptop sleeps.** Before any run longer than a few minutes, check `powercfg /a` / `powercfg /query` and ask Maher to keep it plugged in, lid open, sleep "Never" on mains.
12. **TEST-01:** don't run the test loop while files the tests load are being edited.
13. Reports contain no dates; result JSONs record QEMU, SDP and MuJoCo versions.
14. Plain, short English in docs. Every number you write must come from a committed `results/*.json` or a `docs/decisions.md` entry, and you cite it.

## 3. How to reach everything (the "access points")

| What | Where / how |
|---|---|
| Windows checkout (docs, review, judge mode) | `C:\Users\<user>\Desktop\tether` (the folder Maher opens in Antigravity). Git Bash or PowerShell. |
| Linux host (all QNX/QEMU work) | Ubuntu 24.04 in **WSL2** with nested KVM. From Windows: `wsl.exe -e bash -lc 'cd ~/tether && <command>'`. |
| Linux checkout | `~/tether` in WSL (a separate clone of the same GitHub repo). Run `git fetch && git status` first; pull/push so both clones match. |
| Python on Linux | `~/tether/.venv/bin/python` (MuJoCo 4.0.1, numpy). Standard library only for new tools unless Maher approves. |
| QNX SDP 8.0.6 (+ HAM add-on) | `~/qnx800` in WSL. Before `qcc` or image builds: `source ~/qnx800/qnxsdp-env.sh`. |
| QEMU | `qemu-system-x86_64` 8.2.2 in WSL, q35 + KVM, devices `i6300esb` and `ivshmem-plain`, QMP socket. `scripts/run-qemu.sh`. |
| Build the QNX image | `./tether build` (= `scripts/build-image.sh`, needs the SDP env). |
| Boot it interactively | `./tether run` (= `scripts/run-qemu.sh`). |
| GitHub | Repo `Maher-star-eng/tether` (`origin`), branch `main`. `gh` CLI is signed in as Maher. Push small, verified commits. |
| Gemini API (if you need a second model) | Env var `GEMINI_API_KEY` is set in Windows. Never print or copy the key. Prepaid credit shared with another project: keep calls few. |
| Codex / GPT | **Do not use.** Maher stopped it (weekly cap reached). |

**Your own limits as an agent:** in headless `agy --print` mode you cannot run shell commands (the run aborts). To run commands, work in the **interactive** Antigravity agent, where Maher approves commands. Never use `--dangerously-skip-permissions`.

### Test and run commands (from the repo root in WSL unless noted)
| Purpose | Command |
|---|---|
| All host tests (no SDP needed; also works in Git Bash on Windows) | `scripts/test-host.sh` |
| Judge mode: host tests + evidence table | `./tether judge` (add `--qemu` to also run the demo) |
| Scripted end-to-end demo (DEMO-01) | `./tether demo` (= `.venv/bin/python tools/demo/run_demo_qemu.py`) |
| Watchdog driver suite | `.venv/bin/python tools/wdtctl/run_wdt_qemu.py` |
| Shared-memory driver suite | `.venv/bin/python tools/tetherctl/run_devp_qemu.py` |
| Controller suite | `.venv/bin/python apps/flightctl/test/run_fc_qemu.py` |
| Kicker + HAM suite | `.venv/bin/python apps/kicker/test/run_kh_qemu.py` |
| Fault campaign (CAMP-01) | `.venv/bin/python tools/campaign/run_campaign_qemu.py -n 1000 --seed 42` (`--resume` to continue; journal in `results/raw/campaign-<seed>.jsonl`) |
| 30-minute fault-free flight (FLIGHT-01) | `.venv/bin/python tools/flight30/run_flight30_qemu.py` (read its `--help`) |
| Latency (LAT-01) | `.venv/bin/python tools/latency/run_latency_qemu.py` (read its `--help`) |
| Video clips | `.venv/bin/python tools/video/record_demo.py --fps 30` (see `tools/video/README.md`) |

Each runner writes a JSON into `results/` and raw logs into `results/raw/` (git-ignored). Unit tests sit next to each runner as `test_*.py`.

---

## 4. The plan in one screen (full version: `docs/TETHER_PLAN.md`, `CLAUDE.md` §6–§8)
TETHER: two new QNX 8.0 PCI drivers (`wdt-i6300esb` → `/dev/wdt0`, `devp-ivshmem` → `/dev/tether0`) tie a 500 Hz QNX flight controller (`flightctl`) to a MuJoCo quadrotor on the host. A separate `kicker` kicks the hardware watchdog only while the controller is healthy. Three recovery tiers: crash → HAM restart; hang/overrun → kicker kills, HAM restarts; whole-guest stall → watchdog bite → host ESC safe landing → VM reset → "last reset: WATCHDOG" → resume. Category: Low-level Software; bonus target: Best use of QNX-specific technologies.

## 5. What is finished (all on `main`, all pushed)
| Item | Evidence |
|---|---|
| Both drivers, 20 of 20 unattended QEMU runs each | `results/wdt-qemu-x20.json`, `results/devp-qemu-x20.json` |
| `flightctl` 11/11, `SCHED_SPORADIC` fix (SCHED-06) | `results/fc-qemu-rerun.json`, `results/fc-sched-proof.json` |
| `kicker` + HAM 9/9 (twice), least privilege | `results/kh-qemu.json`, `results/kh-qemu-g286.json` |
| **Gate passed:** scripted demo 7/7 in 3 runs in a row (DEMO-01) | `results/demo-qemu-1..3.json`, `docs/gates/2026-12-08.md` |
| **1,000-fault campaign: 1,000 of 1,000 passed**, 0 tier-1/2 escalations, no VM stall > 100 ms (CAMP-01) | `results/campaign-1000.json` |
| README (judges table, QNX-tech table, diagram, results, lessons), `docs/safety.md` (FMEA-lite + FTTI), `./tether judge` and `./tether demo` | `README.md`, `docs/safety.md`, `tether` |
| Codelab draft, scope sentence matches the driver (CODELAB-04) | `codelab/` |
| Video script and Devpost draft | `docs/submission/video-script.md`, `docs/submission/devpost.md` |
| Flight and latency tools built and unit-tested, rules fixed first (FLIGHT-01, LAT-01) | commit `592173e` |

Parked, not on main: branch `codelab-03-driver` (a stricter watchdog driver; Maher chose not to use it, CODELAB-04). Don't merge it.

## 6. What is in progress right now (Dec 13)
The WSL2 Claude session was running these in order. Check `git log` and `results/` to see how far it got before you start, and never run two QEMU jobs at once.
1. **FLIGHT-01:** the 30-minute flight was running (all false-recovery counts were 0 at 5 minutes). Commit `results/` + a short result block in `docs/decisions.md`.
2. **LAT-01:** `tether-latency`, 6 conditions × 60 s. Commit results + result block.
3. **SOFIE (SOFIE-02, CLAUDE.md §8):**
   - Build ROOT minimally from the existing source checkout at `C:\Users\<user>\Desktop\dev\ROOT` (WSL path `/mnt/c/Users/<user>/Desktop/dev/ROOT`), build dir **outside** the repo, only what SOFIE needs (e.g. `-Dminimal=ON -Dtmva=ON -Dtmva-sofie=ON`). Maher approved this build.
   - Pre-check: generate a header for a dummy 8→16→1 MLP with `kNoWeightFile`; `grep` it: `SOFIE_common.hxx` must be absent; compile with `qcc` for x86_64 QNX against our own column-major `extern "C" sgemm_`. Sources + a short README in `tools/sofie/` (never ROOT or SDP files).
   - **Kill rule:** no QNX-compiling header within 2 h → drop SOFIE silently.
   - Training data: rerun the campaign with `flightctl -F` (the `FEATURES` windows; the 1,000-fault run didn't have them). 400 faults, 100 per class, a new seed (e.g. 7), new results file; keep `results/campaign-1000.json` untouched.
   - Train an MLP on the host, split **by fault**; report AUC, precision, recall, median lead time over the watchdog on a held-out set. **AUC < 0.7 → drop SOFIE.** ONNX → SOFIE header; build the Session once before the RT loop; `doInfer()` with caller-owned buffers; inference time from a per-thread CPU clock. Show the warning on the dashboard only. Total time-box 4–5 h.
4. **Video clips:** `tools/video/record_demo.py` → `drone.mp4`, `dashboard.mp4`, `combined.mp4`, `manifest.json`. Don't commit videos; tell Maher where they are.

## 7. What remains after that
1. Update `README.md` (results table and "For judges"), `docs/submission/devpost.md` and `docs/safety.md` with the FLIGHT-01, LAT-01 and (if it survived) SOFIE numbers. Remove every "results pending".
2. Run `./tether judge` from a clean clone; it must pass.
3. **Video (Maher records it):** screen recording + his voice-over (no face needed), following `docs/submission/video-script.md`, under 2:55, uploaded to YouTube as unlisted.
4. **With Maher's OK only:** open the codelab proposal issue and then the PR on `qnx/codelabs` (`codelab/README.md` explains the format); the REPO-01 history clean-up (backup bundle first, then force-push).
5. **Devpost:** Maher pastes `docs/submission/devpost.md`, adds the video link and the repo URL, and submits by Dec 14.
6. One Community Choice post at most (CLAUDE.md §9).

## 8. How to work
- Small, verified steps. After every change: run the relevant unit tests, then `scripts/test-host.sh`; for QNX code, build with `qcc`; for behaviour, run on QEMU and commit the real output.
- Read the QEMU model source before guessing hardware behaviour (`hw/watchdog/wdt_i6300esb.c`, `hw/misc/ivshmem-pci.c`).
- Commit messages: what changed and why, plus what was not verified. End with `Co-Authored-By: Gemini <noreply@google.com>`.
- Tell Maher in a few plain lines after each finished step: what is done, what failed, what you need from him.
