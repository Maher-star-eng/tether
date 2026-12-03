# Handoff: start here in a new Claude Code session

Chat history stays on the machine where it happened. This file carries the state across sessions
(the Windows dev box and its Ubuntu 24.04 under WSL2, `docs/decisions.md` ENV-02). Update it at the end of every session (plan Part G rule 15).

**Last updated:** 2026-12-02, Windows 11 dev box plus Ubuntu 24.04 in WSL2. QEMU 8.2.2 and KVM work in WSL. **QNX SDP 8.0.6 is installed, with the High Availability Manager add-on** (`docs/decisions.md` ENV-04). **The QNX image builds and boots on q35 under KVM, and the environment exit check passes** (ENV-05, `results/env-qnx-boot.json`). **Kill test (a), the watchdog bite, PASSED (two runs, ENV-06, `docs/gates/2026-11-28.md`, `results/killtest-a.json`).** **Kill test (b) FAILED (both runs, `results/killtest-b.json`), (c) was skipped by Maher, so the gate table gives NO-GO and Maher decides** (`docs/gates/2026-11-28.md` Verdict). Nothing on the fallback was started; no driver work has started either.

## Read first
`CLAUDE.md`, `docs/TETHER_PLAN.md` (Parts D and G), `docs/decisions.md`, this file, `docs/gates/`.

## Schedule
Environment milestone runs to **Nov 25**; the kill test is **Nov 28** (`docs/decisions.md` SCHED-01, SCHED-02). The end-to-end gate moved from Dec 5 to **Dec 8** (SCHED-04, which has the dated work order up to it).
As of **Dec 2** the kill test's date has passed (the SDP arrived on Dec 1, the HAM add-on on Dec 2). **The gate closed on Dec 2 (SCHED-03): (a) passed, (b) failed, (c) skipped.** The verdict is NO-GO by the table and waits for Maher.

## Where things stand

| Piece | State | Tested how |
|---|---|---|
| Repo skeleton, LICENSE, VERSIONS.md | Done | GitHub detects Apache-2.0 |
| QEMU device facts | VERIFIED from source (master, v11.1.3, v8.2.2) | `docs/decisions.md` QEMU-* |
| `scripts/run-qemu.sh`, `scripts/build-image.sh`, `scripts/qemu-base.args` | Done | Real runs 2026-12-02: `./tether build` (4 s), boot on q35 + KVM in 20 s, PIIX3 IDE added for the disk (ENV-05) |
| `tools/probe/pci-probe.c` | Done | Compiles with `-Wall -Wextra -Werror` against the SDP 8.0.6 headers; in the guest it finds both devices and reads the host's marker from BAR2 |
| `tools/envcheck/qnx_boot_check.py` | Boots the image, runs `pci-tool` and `pci-probe` on the serial console, writes `results/env-qnx-boot.json` | Real run, PASS (5 of 5 checks), from a clean `./tether build` |
| `drivers/wdt-i6300esb/esb_hw.{h,c}` | Register layer for the driver | 65 host checks against a fake device that enforces QEMU's access widths |
| `host/qmp/qmp_watch.py` | QMP event logger (kill test a) | 3 tests against a fake QMP server |
| `include/tether_bridge.h` + `host/bridge/abi.py` | Bridge ABI (plan B6) + Python mirror | Layout match, C↔Python round trip, 2-thread seqlock stress (0 torn) |
| `tools/killtest/` | `wdt-bite` (a), `shm-pingpong` (b), host `shm_pingpong.py` | Guest programs: compile with `qcc` (one `printf` fix, ENV-05), in the image's `/system/bin`. **`wdt-bite` ran: kill test (a) passed twice** (needed ECAM config writes, ENV-06). `shm-pingpong` ran in kill test (b) and failed its rate checks. `clock-tick` (read-only) prints the QNX tick. Host side: protocol test with a fake guest |
| `tools/killtest/run_b.py` | Scripted kill test (b): boots the image, `clock-tick`, then two 60 s runs (default priority, `-r 50`) against `shm_pingpong.py`, checks the four thresholds, writes `results/killtest-b.json` | Real run 2026-12-02: FAIL, 5 of 8 checks (QNX tick 1 ms; QEMU/KVM nested in WSL2) |
| `tools/killtest/run_a.py` | Scripted kill test (a): boots the image, QMP watcher, five steps on the serial console, writes `results/killtest-a.json` | Real runs 2026-12-02, PASS 10 of 10 checks (bite 1.0 s after arming, QEMU/KVM nested in WSL2) |
| `docs/gates/2026-11-28.md` | Kill-test runbook | (a) PASSED, (b) FAILED, (c) skipped; NO-GO by the table, Maher decides |
| QNX SDP 8.0.6 in `~/qnx800` (ENV-04) | Installed, with the High Availability Manager add-on | `qcc -V`; test builds for x86_64 and aarch64le, one also with `-lham` (none run) |
| Linux host: Ubuntu 24.04 in WSL2 (ENV-02) | `/dev/kvm` works (nested), QEMU 8.2.2, gcc 13.3.0, venv with mujoco 4.0.1 in `~/tether/.venv` | Raw KVM ioctl probe, `kvm-ok`, `query-kvm` |
| `tools/envcheck/qmp_smoke.py` | QNX-free smoke test: boots QEMU via `scripts/run-qemu.sh` (no disk), QMP checks, writes `results/env-wsl2-smoke.json` | Real run in WSL: PASS (KVM enabled, VM running, 8086:25ab and 1af4:1110 present, BARs as predicted) |
| `scripts/test-host.sh` in WSL | Same 65 C checks + 53 Python tests as on Windows (1 test skipped: Chrome video e2e) | Real run in WSL, 2026-11-24 |
| `host/sim/` + `apps/flightctl/hover_ctl.c` | MuJoCo drone + portable C hover controller | 5 closed-loop tests pass in MuJoCo 4.0.1; mutation check (decisions.md SIM) |

Run all host tests: `scripts/test-host.sh`. In WSL: `cd ~/tether && PYTHON=$HOME/tether/.venv/bin/python bash scripts/test-host.sh` (`PYTHON` must be an absolute path: the script changes directory before it runs Python). On Windows: `PYTHON=python bash scripts/test-host.sh`.

## Next session, in WSL (in order)
Open it with `wsl -d Ubuntu-24.04`, then `cd ~/tether && git pull win main`. Work in `~/tether` (Linux filesystem), not under `/mnt/c`.
1. **Done 2026-11-24 (ENV-02):** `/dev/kvm`, QEMU 8.2.2, packages, `kvm` group, host tests, QNX-free smoke test. Recheck only if something changed: `ls -l /dev/kvm`, `id` (kvm?), `python tools/envcheck/qmp_smoke.py`.
2. **Done 2026-12-01 (ENV-04):** QNX SDP 8.0.6 in `~/qnx800`, VERIFY-QNX-05 closed. Never commit SDP files or the licence (the `.gitignore` already covers `qnx800/`, `.qnx/`, `*.qlic`, `license/`, `licenses/`).
3. **Done 2026-12-02 (ENV-05):** `source ~/qnx800/qnxsdp-env.sh`, `make -C tools/probe && make -C tools/killtest`, `./tether build`, `./tether run` (the guest's serial console is the terminal; `Ctrl-A x` quits QEMU). Rerun the exit check with `python3 tools/envcheck/qnx_boot_check.py`.
4. **Done 2026-12-02 (ENV-05):** environment exit check; VERIFY-QNX-01 (probe and kill-test programs), -02, -03, -05, -06 closed. -04 (q35 needs a PIIX3 IDE controller) waits for Maher.
5. **Done 2026-12-02 (ENV-06):** kill test (a): `python3 tools/killtest/run_a.py`. Result in the gate file.
6. **Done 2026-12-02:** kill test (b): `python3 tools/killtest/run_b.py`. FAILED; (c) skipped. Result and numbers in the gate file. **Stop at the gate:** do not start `wdt-i6300esb`, `devp-ivshmem` or the RadGuard-RT fallback until Maher decides (500 Hz loop, another host, or the fallback).

## Waiting on Maher
- **What to do after the (b) NO-GO** (gate file Verdict). Open choices named there: a 500 Hz loop stated openly, another host, or the RadGuard-RT fallback. Not tried: a lower rate, host-side real-time priority or pinning, a repeat run for the spread.
- Decided 2026-12-02 (relayed by the "Tether plan review" session): the (b) thresholds, q35 + PIIX3 IDE (ENV-05), (c) skipped, gate closed on Dec 2 (SCHED-03).
- **CLAUDE.md wording change for ENV-02: APPLIED 2026-12-02** to CLAUDE.md and `docs/TETHER_PLAN.md` together, on Maher's own yes in the "Tether plan review" session ("Approve all, run (b)"). The original proposal, kept for the record: The "Tether plan review" session relayed an approval on 2026-12-02, but this session does not edit CLAUDE.md on another session's say-so, and `docs/TETHER_PLAN.md` is left alone too so the two files do not disagree (CLAUDE.md: "If the two files disagree, stop and ask Maher"). Maher's own yes in a session that edits those files applies it. CLAUDE.md and `docs/TETHER_PLAN.md` still say native Ubuntu, and the plan names "KVM or timing issues under WSL2" as a risk. Proposed edits:
  - CLAUDE.md §1: `QEMU/KVM only (x86_64, q35, Ubuntu host), no hardware.` → `QEMU/KVM only (x86_64, q35; host is Ubuntu 24.04 under WSL2 with nested KVM, decisions.md ENV-02), no hardware.`
  - CLAUDE.md §1: `All timing numbers are VM numbers. Label them, ...` → add `Label them "QEMU/KVM nested in WSL2" and report comparisons ...`
  - CLAUDE.md §3 diagram: `Host (Ubuntu + KVM)` → `Host (Ubuntu 24.04 on WSL2 + nested KVM)`.
  - CLAUDE.md §6, row Nov 23–25: `Ubuntu + KVM, SDP 8.0, ...` → `Ubuntu 24.04 under WSL2 (nested KVM), SDP 8.0, ...`.
  - `docs/TETHER_PLAN.md`: the same change in the diagram (line 239), the Nov 23–25 row ("Native Ubuntu + KVM (avoid WSL2 for timing)", line 414) and the risk table (line 440, mitigation becomes: external-SSD Ubuntu or same-disk dual boot).
- Make the GitHub repo public? And should `docs/TETHER_PLAN.md` (rivals table, prize targets) be public?
- Optional: a GitHub login inside WSL, so commits can be pushed from `~/tether`. Until then, commit and push from the Windows folder and run `git pull win main` in WSL.

## Notes for whoever continues
- The working copy on Windows moved from `Desktop\New folder` to `Desktop\tether` (no spaces: QNX makefiles dislike them). The old folder is a stale copy.
- This repo's git `user.email` is the GitHub noreply address; keep it that way.
- On Windows, `time.monotonic_ns()` ticks every ~15.6 ms; host timing code uses `time.perf_counter_ns()`.
- Gemini (Antigravity, `gemini-4-carbon-high`) researched the VERIFY-QNX items: `docs/research/qnx80-api-gemini.md`. The parts we re-checked on the QNX pages are facts in `decisions.md` (QNX-DOC-01 to -05). The rest are leads until `qcc` compiles them.
- Confirmed on the first boot (ENV-05): QNX's own `runimage` uses the default `pc` machine, an IDE disk and a bridge NIC. On q35 the image only finds its disk with a PIIX3 IDE controller added (`scripts/qemu-base.args`).
- **QNX config writes (ENV-06):** `pci_device_cfg_wr8/16` reach the device as 32-bit writes, which QEMU's i6300esb ignores. Width-sensitive config writes go through the device's ECAM page (`tools/killtest/pcimap.c` `pcimap_map_cfg()`), and the real `wdt-i6300esb` driver must do the same. Config read-back of `0x60`/`0x68` is not evidence of the armed state (QEMU never stores them); use QMP events.
- Guest serial console: `./tether run` shows it in the terminal and the image starts a root shell on it (no login). The guest programs are in `/system/bin`. Scripted use: `tools/envcheck/qnx_boot_check.py` drives it with an end-of-output marker.
- 1 kHz loop: `ClockPeriod()` cannot change the tick in 8.0 (confirmed). Record the guest's tick before kill test (b).
- WSL2 notes (ENV-02): the Linux username is personal, so keep `/home/...` paths and the username out of the repo, results JSON and videos. `~/tether` has `origin` = GitHub and `win` = the Windows folder; its `user.name`/`user.email` are the same noreply identity (set repo-local, nothing global). Root commands without a password: `wsl -d Ubuntu-24.04 -u root -- <cmd>`. After a group change, `wsl --terminate Ubuntu-24.04` makes it apply. `wsl --shutdown` also reloads `%UserProfile%\.wslconfig` (which is Maher's file, shared with another project: do not edit it without asking).
- The kill-test host tools (`qmp_watch.py`, `shm_pingpong.py`) must run inside WSL, next to QEMU's socket and `/dev/shm/tether`.
- `ivshmem-server` is not in Ubuntu's QEMU packages (ENV-03), so `run-qemu.sh --doorbell` fails until it is built from QEMU 8.2.2's `contrib/` or kill test (c) is skipped.
