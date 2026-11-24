# Handoff: start here in a new Claude Code session

Chat history stays on the machine where it happened. This file carries the state across machines
(the Windows dev box → the Ubuntu host). Update it at the end of every session (plan Part G rule 15).

**Last updated:** 2026-11-24, on the Windows 11 dev box (no Ubuntu, QEMU or SDP yet).

## Read first
`CLAUDE.md`, `docs/TETHER_PLAN.md` (Parts D and G), `docs/decisions.md`, this file, `docs/gates/`.

## Schedule
Environment milestone runs to **Nov 25**; the kill test is **Nov 26** (`docs/decisions.md` SCHED-01). The Dec 5 gate is unchanged.

## Where things stand

| Piece | State | Tested how |
|---|---|---|
| Repo skeleton, LICENSE, VERSIONS.md | Done | GitHub detects Apache-2.0 |
| QEMU device facts | VERIFIED from source (master, v11.1.3, v8.2.2) | `docs/decisions.md` QEMU-* |
| `scripts/run-qemu.sh`, `scripts/build-image.sh` | Written | Argument handling only, with a fake QEMU. Never run against real QEMU or mkqnximage |
| `tools/probe/pci-probe.c` | Written | Compiles only against a **mock** of the QNX PCI API |
| `drivers/wdt-i6300esb/esb_hw.{h,c}` | Register layer for the driver | 65 host checks against a fake device that enforces QEMU's access widths |
| `host/qmp/qmp_watch.py` | QMP event logger (kill test a) | 3 tests against a fake QMP server |
| `include/tether_bridge.h` + `host/bridge/abi.py` | Bridge ABI (plan B6) + Python mirror | Layout match, C↔Python round trip, 2-thread seqlock stress (0 torn) |
| `tools/killtest/` | `wdt-bite` (a), `shm-pingpong` (b), host `shm_pingpong.py` | Guest programs: mock compile only. Host side: protocol test with a fake guest |
| `docs/gates/2026-11-26.md` | Kill-test runbook | Status NOT RUN |
| `host/sim/` + `apps/flightctl/hover_ctl.c` | MuJoCo drone + portable C hover controller | 5 closed-loop tests pass in MuJoCo 4.0.1; mutation check (decisions.md SIM) |

Run all host tests: `scripts/test-host.sh` (on Windows: `PYTHON=python bash scripts/test-host.sh`).

## First session on Ubuntu (in order)
1. Check: `uname -a`, `ls -l /dev/kvm`, `groups` (kvm?), `python3 --version`, `~/qnx800/qnxsdp-env.sh` exists.
2. Ask Maher before installing packages (Part G rule 12). Expected: `qemu-system-x86 qemu-utils socat build-essential python3-venv git`, user in group `kvm`.
3. `qemu-system-x86_64 --version` → record in VERSIONS.md; close VERIFY-QEMU-INSTALLED.
4. `scripts/test-host.sh` must pass.
5. Source the SDP, `./tether build`, boot once with mkqnximage's own runner, copy its QEMU boot arguments into `build/image/qemu-base.args` (VERIFY-QNX-03), then `./tether run`.
6. Build and run `tools/probe` → environment exit check (by Nov 25) (see `tools/probe/README.md`). Fix every VERIFY-QNX-01 name the real compiler rejects; record the fixes in `decisions.md`.
7. Nov 26: follow `docs/gates/2026-11-26.md` exactly. Stop at the gate.

## Waiting on Maher
- Make the GitHub repo public? And should `docs/TETHER_PLAN.md` (rivals table, prize targets) be public?
- Confirm the proposed kill-test (b) thresholds in `docs/gates/2026-11-26.md`.
- Ubuntu on a second SSD + QNX licence + SDP install (only Maher can do these).

## Notes for whoever continues
- The working copy on Windows moved from `Desktop\New folder` to `Desktop\tether` (no spaces: QNX makefiles dislike them). The old folder is a stale copy.
- This repo's git `user.email` is the GitHub noreply address; keep it that way.
- On Windows, `time.monotonic_ns()` ticks every ~15.6 ms; host timing code uses `time.perf_counter_ns()`.
- Gemini (Antigravity, `gemini-4-carbon-high`) researched the VERIFY-QNX items: `docs/research/qnx80-api-gemini.md`. The parts we re-checked on the QNX pages are facts in `decisions.md` (QNX-DOC-01 to -05). The rest are leads until `qcc` compiles them.
- Watch on the first boot: QNX's documented QEMU command may use the `pc` machine with an IDE disk and bridge networking (unconfirmed). If q35 cannot find the boot disk, compare with `pc` and ask Maher before changing the plan's q35.
- 1 kHz loop: `ClockPeriod()` cannot change the tick in 8.0 (confirmed). Record the guest's tick before kill test (b).
