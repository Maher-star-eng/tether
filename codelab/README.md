# codelab

Codelab: **"Why Your QNX Watchdog Never Fires: Saving a Stalled Drone with QEMU's i6300esb"** (`qnx/codelabs` `claat` Markdown template; `docs/decisions.md` `ENV-06`, `CODELAB-01`, `CODELAB-02`, `CODELAB-04`, `STALL-01`).

- Codelab Markdown: [`qnx-watchdog-never-fires/qnx-watchdog-never-fires.md`](qnx-watchdog-never-fires/qnx-watchdog-never-fires.md) (`status: published`).
- Visuals (local PNGs and palette-optimized GIFs under 3 MB each, right next to the `.md` file per `qnx/codelabs` / `claat` layout):
  - `01-wrong-vs-right.gif` — synchronized side-by-side wrong (`pci_device_cfg_wr16/wr8`, `size 4` → frozen countdown → 180° crash) vs. right (exact-width ECAM `size 2` / `size 1` → `1.00 s → 0.00 s` countdown → `991.9 ms` bite → upright landing).
  - `02-i6300esb-map.png`, `04-width-mismatch.png`, `05-ecam-trace-diff.png`, `07-least-privilege-layers.png` — 2× Retina technical diagrams.
  - `03-wrong-way-crash.gif`, `06-right-way-recovery.gif`, `06b-dashboard-watchdog-banner.png` — step-by-step flight + reboot `0x1200` visuals.
- Standalone hands-on code: [`qnx-watchdog-never-fires/demo/`](qnx-watchdog-never-fires/demo/) (`wdt_lab.c`, `test_wdt_lab_host.c`, `Makefile`, `run_codelab_demo.py`, `codelab-demo-result.json`). Leaves `drivers/wdt-i6300esb` untouched.
- Scope and wording rules: never calls the behavior a QNX PCI server bug (`CODELAB-01`: writes arrived as 4-byte writes in this setup); scope matches the real `wdt-i6300esb` driver (`CODELAB-04`); all timings labelled `QEMU/KVM nested in WSL2`.
