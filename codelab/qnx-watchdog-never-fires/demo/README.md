# Standalone Wrong-vs-Right Watchdog Lab (`demo/`)

Hands-on code for the **"Why Your QNX Watchdog Never Fires"** codelab (`../qnx-watchdog-never-fires.md`).

All files here are self-contained and leave `drivers/wdt-i6300esb` and `build/image` untouched:

| File | Purpose |
|---|---|
| `wdt_lab.c` | QNX 8.0 demo tool comparing `-m wrong` (`pci_device_cfg_wr16/wr8`, widened to 4-byte writes in this setup) against `-m ecam` (exact 16-bit/8-bit ECAM stores) and `-b` (`0x1200` boot-cause read) |
| `test_wdt_lab_host.c` | Host-only C11 unit test against `drivers/wdt-i6300esb/test/fake_esb.c` (no QNX SDP or QEMU needed) |
| `Makefile` | `make test-host` (host C11 test) and `make` (`qcc -Vgcc_ntox86_64 -Wall -Wextra -Werror`) |
| `run_codelab_demo.py` | Boots a private `/tmp` QNX image in QEMU with MuJoCo (`--esc-stale-ms 0`) and records the wrong-way crash vs. right-way hardware watchdog bite, safe landing, VM reset, `0x1200` read, and climb back to `1.0 m` |
| `codelab-demo-result.json` | Measured output from `run_codelab_demo.py` (all timings labelled `QEMU/KVM nested in WSL2`) |

## Quick check without QNX SDP

```bash
make -C codelab/qnx-watchdog-never-fires/demo test-host
```

## Build for QNX 8.0 and run on QEMU + MuJoCo

```bash
source ~/qnx800/qnxsdp-env.sh
make -C codelab/qnx-watchdog-never-fires/demo
.venv/bin/python codelab/qnx-watchdog-never-fires/demo/run_codelab_demo.py
```
