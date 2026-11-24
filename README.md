# TETHER

**A real-time robot that survives its own crash.** Two new QNX 8.0 PCI drivers tie a QNX flight
controller to a MuJoCo simulation. A hardware watchdog catches the system when the software falls.

QNX Global Hackathon 2026 entry, category **Low-level Software**.

> **Status: work in progress.** The repository skeleton exists. The drivers are not written yet.
> Build and run instructions will appear here once they have been run for real.

## Layout

| Path | What it holds |
|---|---|
| `drivers/wdt-i6300esb/` | New QNX driver for the QEMU i6300esb watchdog → `/dev/wdt0` |
| `drivers/devp-ivshmem/` | New QNX driver for QEMU ivshmem shared memory → `/dev/tether0` |
| `include/` | Bridge ABI and devctl headers |
| `apps/` | `flightctl`, `kicker`, `seu-inject` (QNX side) |
| `ham/` | High Availability Manager configuration |
| `host/` | MuJoCo plant, bridge, QMP listener, dashboard (Linux host side) |
| `tools/` | Fault campaign, latency tool, PCI probe |
| `scripts/` | Image build and QEMU launch |
| `docs/` | Plan, decisions log with sources, gate reports |
| `codelab/` | Step-by-step tutorial for the watchdog driver |
| `results/` | Committed measurement results |

All timing numbers in this project are **QEMU/KVM numbers, not bare-metal QNX**.

## Licence

Apache-2.0. See [LICENSE](LICENSE).
