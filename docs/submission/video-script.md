# TETHER demo video script (target 2:50, hard limit 2:55)

> All guest and VM timings are measured on **QEMU/KVM nested in WSL2** and are for comparison only. TETHER is an open-source prototype and makes no certification claim.

## Shot by shot

| Time | On screen (window, and the `tools/video` source) | Voice-over | Caption |
|---|---|---|---|
| 0:00–0:10 | Split view: MuJoCo drone (`combined.mp4` left pane, `render_drone.py`) + replayed telemetry (right pane, `cdp.py`) during the stall and watchdog bite | What happens when a real-time flight OS freezes completely, mid-air? With TETHER, the robot survives its own crash. | **TETHER:** real-time QNX 8.0 flight control + hardware watchdog |
| 0:10–0:22 | Architecture diagram (README Mermaid), then `drone.mp4` hovering at 1.0 m | Two new QNX 8.0 PCI drivers connect a 500 Hz flight controller, over shared memory, to a simulated 1 kg quadrotor. | `/dev/tether0` (ivshmem, 500 Hz) + `/dev/wdt0` (i6300esb) |
| 0:22–0:33 | `combined.mp4` + QNX console: `SIGSEGV` injected, `CTL_DIED` → `START` | Tier 1: we crash the controller. The QNX High Availability Manager restarts it in under 12 milliseconds. No reboot. | **Tier 1 crash:** HAM restart, 11.8 ms p99 |
| 0:33–0:46 | `combined.mp4` + console: hang injected, `HANG` at 300 ms, `SIGKILL`, hand-back in the air | Tier 2: we hang the control loop. It's caught at 300 milliseconds, killed, restarted, and gets control back in the air. | **Tier 2 hang:** caught at 300 ms → kill → hand-back in the air |
| 0:46–1:00 | `combined.mp4` + QMP log: `seu-inject stall` pins max-priority loops to both vCPUs; ESC `SAFE` at 300 ms; QMP `WATCHDOG` at about 1.0 s | Tier 3: we starve both virtual CPUs inside QNX. At 300 milliseconds the host starts a safe descent. At one second, the Intel 6300ESB hardware watchdog bites. | **Tier 3 stall:** safe descent at 300 ms → watchdog bite at ~1.0 s |
| 1:00–1:14 | `combined.mp4` + QNX serial console rebooting; drone lands at 0.4 m/s; `BOOT_CAUSE: WATCHDOG`; re-arm; climb to 1 m | While the VM resets, the drone lands. QNX reboots, reads the watchdog's previous-reboot flag, reports "last reset: watchdog", re-arms on the ground and climbs back to one metre. | **Reboot and resume:** `0x1200` → last reset: WATCHDOG → back at 1.0 m |
| 1:14–1:38 | Code: `drivers/common/pcimap.c` and `drivers/wdt-i6300esb/`, next to the `codelab/` page; highlight the 16-bit and 8-bit stores at `0x60` and `0x68` | Building the watchdog driver uncovered a subtle detail. QEMU's 6300ESB model only accepts exact 16-bit and 8-bit config writes, and in our setup they arrived as 4-byte writes, so the watchdog never started. Mapping the device's config page directly fixed it, and became our QNX codelab. | **Exact-width writes:** 16-bit at `0x60`, 8-bit at `0x68` |
| 1:38–1:55 | `docs/safety.md` FTTI table + `dashboard.mp4` | Why 300-millisecond monitors as well as a one-second watchdog? In simulation, a 2-newton push flips a frozen quadrotor within one second. Catching silence at 300 milliseconds starts the safe descent about 700 milliseconds before the watchdog bites. | **FTTI:** ~301 ms takeover < 500 ms push limit (MuJoCo sim) |
| 1:55–2:10 | QNX technologies table: `resmgr`, `SCHED_SPORADIC` (`max_repl=32`), HAM, `procmgr_ability` (`EPERM`/`EACCES`), pulses, `slog2` + `trace_logf` | Under the hood: resource managers, sporadic scheduling tuned to 32 replenishments, HAM, native pulses, slog2, and locked process abilities, so the controller runs unprivileged and can't touch the watchdog. | `resmgr` • `SCHED_SPORADIC` • HAM • `procmgr_ability` • pulses |
| 2:10–2:25 | Terminal: `./tether judge` scrolling past `results/campaign-1000.json`, `wdt-qemu-x20.json`, `devp-qemu-x20.json` | Every claim has evidence: 1,000 of 1,000 injected faults recovered, with no software fault ever needing the watchdog; 20 of 20 unattended runs for both drivers; and one command to check it all, with no QNX licence needed. | **1,000/1,000** campaign • **20/20** drivers • `./tether judge` |
| 2:25–2:38 | `results/sofie-predictor-04.json` + dashboard AI advisory chip (`flightctl-ai`) | An optional ROOT SOFIE neural network runs inside QNX in 0.4 microseconds per window. It warns nearly three seconds before a gradual guest-stall bite, but trades off false alarms against a simple CPU threshold and can't foresee instant freezes. So AI warns; hardware decides. | **AI warns, hardware decides:** ROOT SOFIE (~0.4 µs, advisory only) |
| 2:38–2:50 | `drone.mp4` hovering, fading to an end card: `./tether judge`, `./tether demo`, Apache-2.0, `<REPO_URL>` | Clone the repository and run tether judge on Linux or WSL2, or boot the full QNX guest with tether demo. Thanks for watching. | **TETHER** — Apache-2.0 — `<REPO_URL>` |

## Recording checklist

1. **Setup:** `.venv` with `host/requirements.txt` and `host/requirements-video.txt` (or `ffmpeg` on `PATH`); Chrome, Chromium or Edge for `tools/video/cdp.py`.
2. **Capture order:**
   1. Run the scripted demo (`python3 tools/demo/run_demo_qemu.py`), then `python3 tools/video/record_demo.py --from-run <its kh-*-log.jsonl> <its kh-*-traj.jsonl>` (see `tools/video/README.md`) for `drone.mp4`, `dashboard.mp4`, `combined.mp4` and `manifest.json` (mode-change timestamps).
   2. Terminal recordings at 1920×1080, large monospace font, dark theme: the QNX serial console (`HAM_SETUP`, `CTL_DIED`, `BOOT_CAUSE: WATCHDOG`), the QMP `WATCHDOG` log, and `./tether judge`.
   3. High-DPI PNGs: the Mermaid diagram, the QNX-technologies table, the FTTI table, `drivers/common/pcimap.c`.
   4. Voice-over at 48 kHz mono; cut to the `manifest.json` timestamps so reboot-and-resume ends before 1:15; export 1920×1080, 30 fps, H.264/AAC, under 2:55.
