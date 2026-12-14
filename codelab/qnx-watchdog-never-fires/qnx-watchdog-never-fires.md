id: qnx-watchdog-never-fires
title: Why Your QNX Watchdog Never Fires: Saving a Stalled Drone with QEMU's i6300esb
summary: Arm QEMU's Intel 6300ESB hardware watchdog from QNX 8.0 the obvious way and watch a 500 Hz quadrotor crash during a whole-OS stall; catch the 4-byte config-write trap in a QMP trace, fix it with exact-width ECAM stores, and watch the 1.0 s hardware bite land the drone safely and reboot with 0x1200.
categories: Drivers & Low-level
tags: intermediate
platforms: QEMU
published: 2026-12-14
featured: false
status: draft
authors: Maher-star-eng
feedback_link: https://github.com/qnx/codelabs/issues

<!--
DRAFT (CODELAB-01, CODELAB-02, CODELAB-04 in docs/decisions.md).
Before opening the qnx/codelabs PR: change `status: draft` to `status: published` and run `claat export`.
Wording rule (CODELAB-01): "QEMU's i6300esb model only accepts exact-width config writes; in this setup
the writes arrived as 4-byte writes." Never call this a QNX PCI server bug.
Timing rule (ENV-02): every timing is measured on QEMU/KVM nested in WSL2 and is for comparison only.
-->

# Why Your QNX Watchdog Never Fires: Saving a Stalled Drone with QEMU's i6300esb

## Overview: The Watchdog Trap
Duration: 2:00

A hardware watchdog is the last safety net under a real-time robot. If every CPU core freezes, software monitors freeze with it — only an independent hardware timer can reset the computer and tell the actuator electronics to land safely.

There is just one problem: **a watchdog you have never watched bite is not a watchdog.**

In this hands-on lab from **TETHER** (an open-source QNX 8.0 + MuJoCo quadrotor fault-recovery rig), you wire QEMU's Intel 6300ESB PCI watchdog (`-device i6300esb`) under a 500 Hz QNX 8.0 flight controller, hit a real width trap, and fix it:

1. **Code it the "normal" way** (`pci_device_cfg_wr16` and `pci_device_cfg_wr8`). Both calls return `PCI_ERR_OK`. You stall both QNX virtual CPUs — **the watchdog countdown never moves, and the drone flips 180° into the floor.**
2. **Catch the culprit** with a live QMP memory-region trace (`size 4` arriving at a model that demands exact 1-byte and 2-byte writes).
3. **Fix it with exact-width ECAM stores**, inject the exact same stall, and watch the countdown run **`1.00 s → 0.00 s → BITE`**, land the drone upright, reset the VM, report **`LAST RESET: WATCHDOG` (`0x1200`)**, and climb back to `1.0 m`.

![Wrong vs. Right: frozen countdown and 180-degree crash on the left; 1.0 s hardware countdown, 992 ms bite, and upright safe landing on the right](01-wrong-vs-right.gif)

*Replayed from two recorded QNX 8.0 runs on QEMU/KVM nested in WSL2 (`codelab/qnx-watchdog-never-fires/demo/codelab-demo-result.json`). All timings in this codelab are **QEMU/KVM nested in WSL2** numbers for comparison, not bare-metal claims.*

### What you'll learn

- How QEMU's Intel 6300ESB (`8086:25ab`) two-stage timer, `0x80`→`0x86` unlock gate, and `0x1200` previous-reboot flag work.
- Why injecting a whole-system stall inside QNX (`seu-inject stall`) tests the watchdog honestly while `SIGSTOP` and QMP `stop` do not.
- How to trace guest PCIe config writes from QEMU over QMP (`memory_region_ops_write`).
- How to issue safe, narrow exact-width ECAM stores (`uint16_t` at `0x60`, `uint8_t` at `0x68`) and wrap the hardware in a least-privilege QNX 8.0 resource manager (`/dev/wdt0`, mode `0600`).

### What you'll need

- **QNX SDP 8.0** (tested on 8.0.6 under the free QNX Everywhere non-commercial licence).
- **Linux host with QEMU and KVM** (tested on Ubuntu 24.04 under WSL2 with nested KVM, `qemu-system-x86_64` 8.2.2) plus Python 3.10+ with `mujoco==4.0.1` and `numpy` (`host/requirements.txt`).
- *(No QNX SDP yet?)* Every step includes a host-only C check you can run right away with `gcc`.

### Run this (quick zero-QNX check)

Clone TETHER and run the codelab's standalone host unit test against our software model of QEMU's `i6300esb`:

```bash
git clone https://github.com/Maher-star-eng/tether.git
cd tether
make -C codelab/qnx-watchdog-never-fires/demo test-host
```

### You should see

```text
codelab host test: 12 checks, 0 failures (4-byte config -> 0 bites; exact 2B/1B -> bite + 0x1200)
```

Positive: **Step 1 check:** `test-host` printed `12 checks, 0 failures`. Your host compiler and repo checkout are ready.

---

## Boot the Rig & Meet `i6300esb`
Duration: 4:00

QEMU emulates Intel's 6300ESB watchdog as PCI vendor `0x8086`, device `0x25ab`. Before touching C code, look at its two address spaces in QEMU 8.2.2 (`hw/watchdog/wdt_i6300esb.c`): **every register cares about access width.**

![Intel 6300ESB register architecture and width rules](02-i6300esb-map.png)

- **PCI Config Space** sets the rules: `0x60` (`CONFIG`, **16-bit only**) picks the clock scale and enables reboot when bit 5 is `0`; `0x68` (`LOCK`, **8-bit only**) starts the timer when bit 1 is `1`.
- **BAR0 MMIO (16 bytes)** runs the countdown: stage 1 (`0x00`) expires into stage 2 (`0x04`), and **stage-2 expiry emits a QMP `WATCHDOG` event and resets the VM**.
- **Unlock before every preload or kick:** write `0x80`, then `0x86` to `0x0c`. The very next write is accepted (`0x0100` to kick, `0x0200` to clear the reboot flag), then the registers re-lock immediately.

Negative: **Never set `LOCK` bit 0 (`0x01`) while developing.** Bit 0 is hardware "nowayout": once latched, nothing can stop or re-time the watchdog until a full VM reset.

### Run this

Build the standalone lab tool (`wdt-lab`) and boot QNX 8.0 on QEMU `q35` with `-device i6300esb -action watchdog=reset`, shared memory (`ivshmem-plain`), and a QMP socket:

```bash
source ~/qnx800/qnxsdp-env.sh
make -C codelab/qnx-watchdog-never-fires/demo
./tether build
./tether run
```

Inside the QNX guest serial console, confirm both PCI devices are on the bus:

```bash
pci-tool -d 8086:25ab
/system/bin/pci-probe -d
```

*(Press `Ctrl-A` then `x` to exit interactive QEMU when done.)*

### You should see

```text
B000:D05:F00 @ idx 5
    vid/did: 8086/25ab <Intel Corporation, 6300ESB Watchdog Timer>
    BAR0: 16B MEM @ 0xfebd6000
```

Positive: **Step 2 check:** `wdt-lab` compiled with `qcc -Wall -Wextra -Werror`, and QNX sees `8086/25ab` with a 16-byte BAR0.

---

## Arm It the "Normal" Way — and Crash the Drone
Duration: 6:00

Open `codelab/qnx-watchdog-never-fires/demo/wdt_lab.c` and look at the textbook QNX PCI config-write callbacks (`-m wrong`):

```c
/* Path A ("wrong"): textbook pci_device_cfg_wr16/wr8 calls. */
static int wrong_cfg_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    pci_err_t err = pci_device_cfg_wr16(g_map.hdl, off, v, NULL); /* 0x60 CONFIG */
    g_wr16_pci_rc = (int)err;
    return err == PCI_ERR_OK ? 0 : -EIO;
}

static int wrong_cfg_wr8(void *ctx, unsigned off, uint8_t v)
{
    (void)ctx;
    pci_err_t err = pci_device_cfg_wr8(g_map.hdl, off, v, NULL);  /* 0x68 LOCK (enable) */
    g_wr8_pci_rc = (int)err;
    return err == PCI_ERR_OK ? 0 : -EIO;
}
```

Now put the drone's life in that code's hands:
- `flightctl` hovers the 1.0 kg MuJoCo quadrotor at `(0, 0, 1.0)` m at 500 Hz.
- We turn off the host ESC's software staleness timeout (`--esc-stale-ms 0`) so **only** the `i6300esb` hardware watchdog can trigger a safe landing.
- Just after a small `0.35 N` side breeze makes `flightctl` lean slightly to hold position, we freeze **both** QNX vCPUs inside the guest with `seu-inject stall -d 4000` (max-priority `SCHED_FIFO` busy loops pinned to every vCPU).

Negative: **Never test a QEMU watchdog with host `SIGSTOP` or QMP `stop`.** QEMU's `i6300esb` runs on `QEMU_CLOCK_VIRTUAL`: QMP `stop` freezes the watchdog clock along with the guest, and `SIGSTOP` delays the timer callback until resume. Always stall **inside** QNX (`seu-inject stall`).

### Run this

Run the automated lab harness (which boots a private `/tmp` image containing `wdt-lab`, flies the wrong-way test first, then the fixed test):

```bash
.venv/bin/python codelab/qnx-watchdog-never-fires/demo/run_codelab_demo.py
```

### You should see (Run 1 — `wrong` mode)

```json
{
  "mode": "wrong",
  "wdt_lab_armed": {
    "src": "wdt-lab", "event": "armed", "mode": "wrong",
    "cfg_wr16_rc": 0, "cfg_wr8_rc": 0,
    "bite_after_ms": 1000, "kick_ms": 50
  },
  "qmp_watchdog_count": 0,
  "max_tilt_after_stall_deg": 180.0,
  "min_z_after_stall_m": 0.017,
  "flipped_over_60_deg": true
}
```

![Wrong-way flight: pci_device_cfg_wr16/wr8 return PCI_ERR_OK, countdown stays frozen during stall, 0 QMP events, and the quadrotor flips 180 degrees into the floor](03-wrong-way-crash.gif)

Both `pci_device_cfg_wr16` and `pci_device_cfg_wr8` returned `0` (`PCI_ERR_OK`). Yet 3+ seconds into a complete OS freeze, **`qmp_watchdog_count` is `0`**, the countdown never moved, and the locked-in rotor torque flipped the drone **180.0°** upside-down onto the floor (`z = 0.017 m`).

Positive: **Step 3 check:** Confirm `"cfg_wr16_rc": 0`, `"cfg_wr8_rc": 0`, `"qmp_watchdog_count": 0`, and `"flipped_over_60_deg": true` in the `wrong` output. You just reproduced the silent failure!

---

## Catch the Culprit in QEMU's Trace
Duration: 6:00

Why did a write that returned `PCI_ERR_OK` leave the hardware timer dead? Reading `0x60` and `0x68` back returns `0x0000` and `0x00` either way (QEMU's `i6300esb` keeps enable state internally rather than in config-space bytes). Instead of guessing, ask QEMU what actually hit its PCIe MMCFG region (`pcie-mmcfg-mmio`).

### Run this

Run TETHER's QMP width-trace probe, which toggles QEMU's `memory_region_ops_write` trace event over QMP right around the config writes:

```bash
.venv/bin/python tools/killtest/run_cfg_width.py
```

*(Or inspect the committed trace output directly in `results/env06-cfg-width.json`.)*

### You should see

```text
memory_region_ops_write ... addr 0xb0028068 value 0x10   size 4 name 'pcie-mmcfg-mmio'
memory_region_ops_write ... addr 0xb0028060 value 0x1103 size 4 name 'pcie-mmcfg-mmio'
```

![Root-cause trace: 8-bit and 16-bit guest calls arrive as size 4 and miss QEMU's exact-width branches](04-width-mismatch.png)

Look at `size 4` on both lines:

1. Your QNX code asked for an **8-bit** write at `0x68` and a **16-bit** write at `0x60`. In this setup, both arrived at `pcie-mmcfg-mmio` as **4-byte writes** (`size 4`).
2. In QEMU 8.2.2 (`hw/watchdog/wdt_i6300esb.c`), `i6300esb_config_write()` checks `addr == 0x60 && len == 2` and `addr == 0x68 && len == 1`. Every other length falls through to `pci_default_write_config()`, which never starts the watchdog timer.

**QEMU's `i6300esb` model only accepts exact-width config writes; in this setup the writes arrived as 4-byte writes.**

*(What about `_pci_device_cfg_wr8/16` in `<pci/hw_cfgspace.h>`? Those belong to `libpci_hw_common` for PCI-server hardware modules; linking them into a driver process fails on server-internal `hw_rd`/`hw_wr` symbols — `results/env06-cfg-width.json`.)*

Positive: **Step 4 check:** In `results/env06-cfg-width.json` under `methods.server.widths`, verify `asked_bits: 8` and `asked_bits: 16` both show `seen_bytes: 4`.

---

## Fix It: Exact-Width ECAM Stores
Duration: 6:00

PCI Express maps each function's 4 KB configuration space into physical memory (**ECAM**). If we map **only** the watchdog's own 4 KB page and write `uint16_t` and `uint8_t` with `volatile` stores, the CPU issues real 2-byte and 1-byte transactions.

On QEMU's `q35` machine, the ECAM base physical address sits in the host bridge's `PCIEXBAR` register (`8086:29c0`, offset `0x60`):

```c
/* Read ECAM base from q35 host bridge (8086:29c0) via the PCI server */
pci_bdf_t mch = pci_device_find(0, 0x8086, 0x29c0, PCI_CCODE_ANY);
uint32_t lo = 0, hi = 0;
pci_device_cfg_rd32(mch, 0x60, &lo);
pci_device_cfg_rd32(mch, 0x64, &hi);

unsigned shift = 28u - ((lo >> 1) & 3u);
uint64_t base = (((uint64_t)hi << 32) | lo) & ~((1ull << shift) - 1ull);
uint64_t phys = base + (((uint64_t)PCI_BUS(bdf) << 20) |
                        ((uint64_t)PCI_DEV(bdf) << 15) |
                        ((uint64_t)PCI_FUNC(bdf) << 12));

volatile uint8_t *cfg = mmap_device_memory(NULL, 4096,
                            PROT_READ | PROT_WRITE | PROT_NOCACHE, 0, phys);

/* Guard: refuse the page unless vendor:device match 8086:25ab */
assert(*(volatile uint16_t *)(cfg + 0x00) == 0x8086);
assert(*(volatile uint16_t *)(cfg + 0x02) == 0x25ab);

/* Exact-width stores: 2 bytes at 0x60, 1 byte at 0x68 */
*(volatile uint16_t *)(cfg + 0x60) = 0x0003;   /* CONFIG: size 2 */
*(volatile uint8_t  *)(cfg + 0x68) = 0x02;     /* LOCK:   size 1 (enable) */
```

![ECAM page resolution and before/after QMP trace comparison](05-ecam-trace-diff.png)

### Run this

Check the ECAM half of the QMP trace in `results/env06-cfg-width.json`:

```bash
.venv/bin/python -c "import json; print(json.dumps(json.load(open('results/env06-cfg-width.json'))['methods']['ecam']['seen_by_qemu'][:2], indent=2))"
```

### You should see

```json
[
  {
    "op": "write", "offset": "0x68", "value": "0x40", "size_bytes": 1,
    "line": "memory_region_ops_write ... addr 0xb0028068 value 0x40 size 1 name 'pcie-mmcfg-mmio'"
  },
  {
    "op": "write", "offset": "0x60", "value": "0x4403", "size_bytes": 2,
    "line": "memory_region_ops_write ... addr 0xb0028060 value 0x4403 size 2 name 'pcie-mmcfg-mmio'"
  }
]
```

Positive: **Step 5 check:** `0x68` now arrives with `"size_bytes": 1` (`size 1`) and `0x60` arrives with `"size_bytes": 2` (`size 2`). *(Note: `PCIEXBAR` is specific to QEMU `q35`; on physical x86/Arm boards, firmware provides the ECAM base through the ACPI `MCFG` table.)*

---

## Run the Same Stall: Countdown → Bite → Safe Landing → `0x1200` Reboot
Duration: 6:00

Now look at Run 2 (`ecam` mode) from `run_codelab_demo.py` — **the exact same QNX image, the exact same `0.35 N` breeze, and the exact same `seu-inject stall -d 4000`**, switching only `-m wrong` to `-m ecam`.

### Run this

Inspect the saved JSON from your Step 3 run (`codelab-demo-result.json`), or run TETHER's full 7-step scripted demo (`./tether demo`):

```bash
cat codelab/qnx-watchdog-never-fires/demo/codelab-demo-result.json
```

### You should see (Run 2 — `ecam` mode)

```json
{
  "mode": "ecam",
  "qmp_watchdog_count": 1,
  "stall_to_qmp_watchdog_ms_host": 991.89,
  "max_tilt_after_stall_deg": 34.3,
  "flipped_over_60_deg": false,
  "boot_cause_after_reset": {
    "src": "wdt-lab", "event": "boot_cause",
    "boot_cause": "WATCHDOG", "reload_raw": "0x1200"
  },
  "rearmed_and_returned_to_1m": true
}
```

![ECAM fix in action: 1.00 s countdown ticks down to 0.00 s, bites at 991.9 ms, levels and lands the drone upright, reboots QNX with 0x1200 LAST RESET: WATCHDOG, and climbs back to 1.00 m](06-right-way-recovery.gif)

Watch the chain reaction (all timings **QEMU/KVM nested in WSL2**):
1. **Countdown `1.00 s → 0.00 s → BITE`:** `991.9 ms` after the stall command (`993.9 ms` single-run baseline in `results/wdt-qemu.json`; **`995.6–1009.5 ms`** across 20 unattended runs in `results/wdt-qemu-x20.json`), stage 2 expires and QEMU emits `{"event": "WATCHDOG", "data": {"action": "reset"}}`.
2. **Mid-air catch & safe landing:** The host ESC enters `SAFE` within `0.05 ms` of the QMP event (`results/kh-qemu.json`), catches the drone at `34.3°` tilt, levels it back to `0.0°`, and lands at `0.4 m/s` while QEMU resets the VM.
3. **Post-reboot proof (`0x1200`) & resume:** QNX boots clean, `wdt-lab -b` performs a **16-bit** read of BAR0 + `0x0c` and gets **`0x1200`** (`LAST RESET: WATCHDOG`), the telemetry dashboard lights up red, and after 200 fresh 500 Hz commands on the ground the drone climbs back to `1.00 m`!

![TETHER telemetry scope during the watchdog bite and safe descent (QNX 8.0 in QEMU/KVM nested in WSL2, replay of recorded run demo-qemu-4)](06b-dashboard-watchdog-banner.png)

Negative: **Width trap #2:** `0x1200` is returned **only** by a **16-bit** read of BAR0 + `0x0c`. In QEMU's model, 8-bit and 32-bit reads of `0x0c` always return `0`!

Positive: **Step 6 check:** Confirm `"qmp_watchdog_count": 1`, `"flipped_over_60_deg": false`, `"reload_raw": "0x1200"`, and `"rearmed_and_returned_to_1m": true`.

---

## Lock It Down: `/dev/wdt0` Resource Manager & Safety Scope
Duration: 5:00

In a real flight stack, the flight controller must **never** map PCI registers or kick its own watchdog — a runaway loop could keep kicking while flying upside-down. TETHER wraps the ECAM + BAR0 logic in a dedicated QNX 8.0 resource manager, `drivers/wdt-i6300esb` (`/dev/wdt0`), paired with a separate `kicker` process.

![Production least-privilege safety scope for /dev/wdt0 (CODELAB-04)](07-least-privilege-layers.png)

Why bypassing the PCI server for `0x60` and `0x68` is safe here (`CODELAB-04`):
- **Only two vendor registers on one verified page.** Enumeration, BAR sizing, and all config reads stay with the PCI server. ECAM writes touch only `0x60` and `0x68` after verifying `8086:25ab` at offsets `0` and `2`.
- **Only when `kicker` asks, and only `kicker` can open `/dev/wdt0`.** `wdt-i6300esb` writes `0x60`/`0x68` only while handling `WDT_SET_TIMEOUT`, `WDT_ENABLE`, or `WDT_DISABLE`. It keeps its I/O privilege, and access control is enforced by `/dev/wdt0` (`mode 0600`, owned by `kicker`'s UID `1001`). `flightctl` runs unprivileged (`uid 1000` with `procmgr_ability` locked) and gets **`EACCES` (errno 13)** on `/dev/wdt0` and **`EPERM` (errno 1)** on `ThreadCtl(_NTO_TCTL_IO)`. *(A stricter design arms once at driver start-up and drops I/O privilege, at the cost of requiring `kicker` to start within one watchdog timeout on every boot.)*
- **Never kicks itself, never disarms on exit.** If someone kills `wdt-i6300esb` (`slay wdt-i6300esb`), the hardware timer keeps running and still bites at **`1002.0 ms`** (`993.7–1004.1 ms` across 20 runs in `results/wdt-qemu-x20.json`, **QEMU/KVM nested in WSL2**).

Negative: **Don't generalize the ECAM bypass.** For standard PCI registers and capabilities, always go through QNX's PCI server.

### Run this

Run the 11-step automated `wdt-i6300esb` QEMU driver suite (including `wdtctl`, boot-cause caching/clearing, and dead-driver `slay` bite):

```bash
.venv/bin/python tools/wdtctl/run_wdt_qemu.py
```

### You should see

```text
wdt-qemu: 11 of 11 steps PASS (QEMU/KVM nested in WSL2)
```

Positive: **Step 7 check:** All 11 `wdt-i6300esb` steps pass (the 20-run unattended record is committed in `results/wdt-qemu-x20.json`: `20 of 20`).

---

## Wrap-Up & Full 1,000-Fault Rig
Duration: 2:00

You started with two config writes that returned `PCI_ERR_OK` and crashed a quadrotor, traced them to 4-byte transactions inside QEMU, fixed them with two exact-width ECAM stores, and locked the hardware behind a least-privilege QNX 8.0 resource manager.

### Keep this width cheat-sheet handy (`PCI 8086:25ab` in QEMU)

| Space & Offset | Register | Required Width | What happens with the wrong width |
|---|---|---|---|
| Config `0x60` | `CONFIG` | **16-bit write** | Falls through to generic config space; scale & reboot bits ignored |
| Config `0x68` | `LOCK` | **8-bit write** | Falls through to generic config space; **watchdog never starts** |
| BAR0 `0x00`, `0x04` | `TIMER1`, `TIMER2` | **32-bit write** (after `0x80`→`0x86`) | Consumes the unlock and leaves preload unchanged |
| BAR0 `0x0c` | `RELOAD` (kick / clear / boot flag) | **16-bit write & 16-bit read** | Wrong-width write consumes unlock and does nothing; 8/32-bit read returns `0` instead of `0x1200` |

### Run this (verify the entire TETHER evidence pack)

Run TETHER's judge command (works on Linux or WSL2 even without QNX SDP or QEMU) to run all **1,649 host C checks + 206 Python tests** and inspect the committed **1,000-fault campaign** (`1,000 of 1,000` crashes, hangs, overruns, and whole-guest stalls recovered, `results/campaign-1000.json`):

```bash
./tether judge
```

### You should see

```text
== all host tests passed
...
| results/campaign-1000.json | 1,000-fault campaign across 4 classes (CAMP-01) | 1000 of 1000 pass |
| results/wdt-qemu-x20.json  | wdt-i6300esb 11-step suite (20 unattended runs) | 20 of 20          |
All timings: QEMU/KVM nested in WSL2, for comparison only.
```

Positive: **Final check:** `./tether judge` exits `0` with `== all host tests passed`. Your watchdog fires, your drone lands upright, and every claim is backed by measured evidence!
