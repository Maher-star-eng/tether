id: qnx-watchdog-never-fires
title: Why Your QNX Watchdog Never Fires: Driving QEMU's i6300esb from QNX 8.0
summary: Write a QNX 8.0 resource manager for QEMU's Intel 6300ESB watchdog, find out why the obvious enable sequence never makes it bite, and prove the fix with a QMP WATCHDOG event, a VM reset and a boot-cause read.
categories: Drivers & Low-level
tags: intermediate
platforms: QEMU
published: YYYY-MM-DD
featured: false
status: draft
authors: Maher-star-eng
feedback_link: https://github.com/qnx/codelabs/issues

<!--
DRAFT (CODELAB-01, CODELAB-02 in the TETHER repo's docs/decisions.md). Not yet checked with claat.
Before the proposal issue: fill in `published`, confirm `categories` against the existing topics,
and resolve the DRAFT NOTE in the step "Why bypassing the PCI server here is safe".
Wording rule: "QEMU's i6300esb model only accepts exact-width config writes; this path widened
them." It is never called a QNX bug.
-->

# Why Your QNX Watchdog Never Fires: Driving QEMU's i6300esb from QNX 8.0

## Overview
Duration: 3:00

A hardware watchdog is the last line of defence of a real-time system: if the software stops kicking it, the hardware resets the machine. That only helps if the watchdog actually fires. In this codelab you write a QNX 8.0 driver for the Intel 6300ESB watchdog that QEMU emulates (`-device i6300esb`), and you meet a trap: the textbook enable sequence returns success, and the watchdog never bites.

You will find out why by watching the guest's PCI configuration writes from the QEMU side, fix it, and then prove the fix end to end: a QMP `WATCHDOG` event, a VM reset, and "last reset: WATCHDOG" read back after the reboot.

The driver comes from TETHER, an open-source QNX hackathon project in which a hardware watchdog catches a QNX flight controller when its software stalls.

### What you'll learn

- How the 6300ESB watchdog works: two timer stages, an unlock sequence, and register widths that matter.
- How to find a PCI device and map its registers with the QNX 8.0 PCI server API.
- How to see which access width actually reached a QEMU device.
- Why `pci_device_cfg_wr8()` and `pci_device_cfg_wr16()` did not enable this watchdog, and how to write those two registers with the exact width.
- How to wrap the device in a resource manager (`/dev/wdt0`) that only one trusted process may open.

### What you'll need

- A QNX Everywhere (non-commercial) licence and QNX SDP 8.0.
- A Linux host with QEMU and KVM. This codelab was tested with QEMU 8.2.2 on Ubuntu 24.04 under WSL2 with nested KVM.
- An x86_64 QNX image built with `mkqnximage --type=qemu --arch=x86_64`.
- Basic C, and some familiarity with QNX resource managers.

## Meet the device
Duration: 5:00

QEMU's `i6300esb` is a PCI device, vendor `0x8086`, device `0x25ab`. Everything below comes from QEMU's model, `hw/watchdog/wdt_i6300esb.c`; it is worth reading before you write a driver for any emulated device.

**Two registers in PCI configuration space:**

| Offset | Name | Width | Bits used here |
|---|---|---|---|
| `0x60` | CONFIG | 16-bit | bit 2: clock scale (1 = 1 MHz, 0 = 1 kHz); bit 5: **disables** reboot (keep it 0); bits 0–1: stage-1 interrupt type |
| `0x68` | LOCK | 8-bit | bit 1: enable; bit 0: lock ("nowayout": once set, the watchdog can't be stopped until reset) |

**Four registers in BAR0, a 16-byte MMIO block:**

| Offset | Register |
|---|---|
| `0x00` | timer 1 preload |
| `0x04` | timer 2 preload |
| `0x08` | GINTSR |
| `0x0c` | reload |

**How it counts:** stage 1 runs down, then stage 2 runs down, and only the end of stage 2 resets the machine. Each preload is 20 bits. With the 1 kHz scale, one preload unit is about 1 ms. QEMU does not implement the stage-1 interrupt; it only prints a message.

**Unlock:** every write to a preload or to the reload register must be preceded by the unlock sequence: write `0x80`, then `0x86`, to `0x0c`. The next write is accepted, then the registers lock again.

**Kick:** unlock, then write `0x100` to `0x0c`.

**After a watchdog reset:** a 16-bit read of `0x0c` returns `0x1200`. That flag survives the reset, so a driver can tell a watchdog reboot from a normal one.

Negative: Never set the LOCK bit (bit 0) while you develop. Once it is set, the only way to stop the watchdog is a VM reset.

## Start QEMU with the watchdog and QMP
Duration: 3:00

Add the device, choose what a bite does, and open a QMP socket so the host can see the bite:

```bash
qemu-system-x86_64 -enable-kvm -machine q35 -cpu host -smp 2 \
  -device i6300esb -action watchdog=reset \
  -qmp unix:/tmp/tether-qmp.sock,server=on,wait=off \
  ...your image arguments...
```

With `-action watchdog=reset`, QEMU first emits a QMP `WATCHDOG` event and then resets the VM. A host program connected to the QMP socket therefore learns about the bite before the guest reboots.

In the guest, check that the device is there (`pci-tool` lists `8086:25ab`).

## Find the device and map BAR0
Duration: 8:00

The QNX 8.0 PCI server API finds the device and tells you where BAR0 is. Mapping device memory needs I/O privilege, so take it first:

```c
#include <pci/pci.h>
#include <sys/mman.h>
#include <sys/neutrino.h>

if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) { /* needs root or the right abilities */ }

pci_bdf_t bdf = pci_device_find(0, 0x8086, 0x25ab, PCI_CCODE_ANY);
pci_err_t err;
pci_devhdl_t hdl = pci_device_attach(bdf, pci_attachFlags_DEFAULT, &err);

pci_ba_t ba[6];
int_t nba = 6;
pci_device_read_ba(hdl, &nba, ba, pci_reqType_e_UNSPECIFIED);
/* pick the entry with ba[i].bar_num == 0 */
volatile uint8_t *bar0 = mmap_device_memory(NULL, 16, PROT_READ | PROT_WRITE | PROT_NOCACHE,
                                            0, ba[i].addr);
```

Link with `-lpci`. The full version, with error handling, is `drivers/common/pcimap.c` in the TETHER repo.

Positive: Width matters in BAR0 too. In QEMU's model the preloads only take effect as **32-bit** writes, and the kick and the flag clear only as **16-bit** writes. A write with the wrong width still uses up the unlock, and does nothing.

## The obvious enable, and a watchdog that never fires
Duration: 5:00

The configuration registers are ordinary PCI config space, so the obvious move is the PCI server's config-write calls:

```c
/* Stage-1 interrupt disabled (type 3), 1 kHz scale, reboot enabled (bit 5 clear) */
pci_device_cfg_wr16(hdl, 0x60, 0x0003, NULL);   /* CONFIG */

/* ...unlock + write the two preloads (32-bit MMIO), as above... */

pci_device_cfg_wr8(hdl, 0x68, 0x02, NULL);      /* LOCK: enable */
```

Both calls return `PCI_ERR_OK`. You stop kicking and wait. Nothing happens: no QMP event, no reset.

Read the registers back and you get the reset values: `0x60` reads `0x0000`, `0x68` reads `0x00`. QEMU's handlers for these two registers don't store anything (the real state lives inside the model), so a read-back can't tell you much. You need to see what the device actually received.

## Watch what QEMU received
Duration: 8:00

QEMU can trace every access to the guest's memory regions. PCIe configuration space on q35 is a memory region called `pcie-mmcfg-mmio`, so switch the trace events on over QMP just around the writes:

```json
{"execute": "trace-event-set-state", "arguments": {"name": "memory_region_ops_write", "enable": true}}
```

Repeat the enable sequence, switch the event off again, and look for lines like these (from the test run behind this codelab):

```
memory_region_ops_write ... addr 0xb0028068 value 0x10 size 4 name 'pcie-mmcfg-mmio'
memory_region_ops_write ... addr 0xb0028060 value 0x1103 size 4 name 'pcie-mmcfg-mmio'
```

The guest asked for an 8-bit write to `0x68` and a 16-bit write to `0x60`. In this setup both arrived as **4-byte** writes.

Now look at the receiving end. In QEMU 8.2.2, `i6300esb_config_write()` handles `0x60` only when the access length is 2, and `0x68` only when the length is 1. Any other width falls through to the generic config-space handler, which stores the bytes and never touches the watchdog's state. So the timer never starts.

**QEMU's i6300esb model only accepts exact-width config writes; this path widened them.**

Is there a config-write call that keeps the width? The TETHER project looked in SDP 8.0.6:

- `libpci` exports `pci_device_cfg_wr8/16/32/64`; in this guest all of them reached the device as 4-byte writes.
- `<pci/hw_cfgspace.h>` declares `_pci_device_cfg_wr8/16/32` in `libpci_hw_common`. That library is meant for the PCI server's own hardware modules: linking it into a driver fails on symbols (`hw_rd`, `hw_wr`, `hw_get_mod_version`) that the server provides.

No exact-width config write was found that a driver process can use.

## Write the two registers with the exact width
Duration: 10:00

PCIe has a second way into configuration space: ECAM, which maps each function's 4 KB of config space into physical memory. A store of 1 or 2 bytes there arrives as exactly 1 or 2 bytes.

On QEMU's q35 machine, the ECAM base is in the host bridge's `PCIEXBAR` register (host bridge `8086:29c0`, config offset `0x60`, 64-bit):

```c
pci_bdf_t mch = pci_device_find(0, 0x8086, 0x29c0, PCI_CCODE_ANY);
uint32_t lo, hi;
pci_device_cfg_rd32(mch, 0x60, &lo);       /* reads go through the PCI server as usual */
pci_device_cfg_rd32(mch, 0x64, &hi);

unsigned size_code = (lo >> 1) & 3u;       /* 0: 256 MB, 1: 128 MB, 2: 64 MB; bit 0 = enabled */
unsigned shift = 28u - size_code;
uint64_t base = (((uint64_t)hi << 32) | lo) & ~((1ull << shift) - 1ull);
uint64_t page = base + ((uint64_t)PCI_BUS(bdf) << 20 | (uint64_t)PCI_DEV(bdf) << 15 |
                        (uint64_t)PCI_FUNC(bdf) << 12);

volatile uint8_t *cfg = mmap_device_memory(NULL, 4096, PROT_READ | PROT_WRITE | PROT_NOCACHE, 0, page);
```

Before trusting the page, check that it really is the watchdog: the vendor and device IDs at offsets 0 and 2 must read `0x8086` and `0x25ab`. Then write the two registers with real 2-byte and 1-byte stores:

```c
*(volatile uint16_t *)(cfg + 0x60) = 0x0003;   /* CONFIG, 16-bit */
*(volatile uint8_t  *)(cfg + 0x68) = 0x02;     /* LOCK enable, 8-bit */
```

The same trace now shows `size 2` for `0x60` and `size 1` for `0x68`, and the watchdog starts counting.

Positive: This recipe is specific to QEMU's q35 machine, which is what this codelab targets. On a real board, the ECAM base comes from the firmware (the ACPI MCFG table), not from a q35 register.

## Why bypassing the PCI server here is safe
Duration: 4:00

Going around the PCI server deserves a careful argument, so here is the scope:

- **Only two registers.** `0x60` and `0x68` are vendor-specific registers above the standard header. The driver never writes the command register, the BARs or any capability through ECAM. Enumeration, BAR assignment and every config **read** stay with the PCI server.
- **Only the right page.** The driver maps exactly one 4 KB page, the watchdog's own, and refuses to use it unless the IDs in it match `8086:25ab`.
- **Only when the kicker asks, and only the kicker can ask.** The driver writes these two registers only while handling a `WDT_SET_TIMEOUT`, `WDT_ENABLE` or `WDT_DISABLE` request on `/dev/wdt0`. Only the kicker's user can open `/dev/wdt0` (mode 0600). The driver keeps its I/O privilege for its whole life, so the protection is the device node's owner and mode, not a dropped privilege. The flight controller runs as another user and is refused both doors: `EACCES` on `/dev/wdt0` and `EPERM` on the hardware.

A stricter design writes the two registers once at start-up and then drops the I/O privilege. The catch: arming at start-up means nothing may stop the watchdog without a reboot, so the kicker has to be running within one timeout of the driver starting, or every boot ends in a bite.

Negative: Don't generalise this. For any other config register, use the PCI server. The bypass exists for two registers whose emulated device only accepts exact-width writes.

## Wrap it in a resource manager
Duration: 8:00

A watchdog belongs to one trusted process: the one that decides whether the system is healthy. TETHER's driver exposes `/dev/wdt0` as a QNX resource manager:

```
wdt-i6300esb [-u UID] [-g GID] [-m MODE] [-v]
```

- `/dev/wdt0` is mode `0600` by default, owned by `-u`/`-g`, the kicker's user. Any other user is refused at `open()` (`EACCES`).
- The devctls are `WDT_SET_TIMEOUT`, `WDT_ENABLE`, `WDT_DISABLE`, `WDT_KICK`, `WDT_GET_STATUS` and `WDT_GET_BOOT_CAUSE` (in `include/tether_devctl.h`). Devctls that change state need the file opened for writing.
- The driver **never kicks on its own**. A watchdog that kicks itself only proves that the driver is alive.
- The driver **never disables the watchdog when it exits**. If the driver dies, the watchdog still protects the system.
- The boot cause is read once at start-up, cached, and then the hardware flag is cleared. Otherwise a later normal reboot would still say "WATCHDOG".
- Every event goes to `slog2`, with matching `trace_logf()` markers so it lines up in the System Profiler.

A small command-line tool, `wdtctl`, drives the devctls:

```
wdtctl status | boot-cause | set STAGE1_US STAGE2_US | enable | disable | kick | run -k MS -d SEC
```

## Prove it bites
Duration: 8:00

On the host, connect to the QMP socket and wait for events. In the guest:

```
wdt-i6300esb &
wdtctl set 500000 500000     # stage 1 + stage 2 = about 1 s
wdtctl run -k 100 -d 5       # kick every 100 ms for 5 s: no bite
wdtctl enable                # arm, and don't kick
```

About a second later the host receives:

```json
{"event": "WATCHDOG", "data": {"action": "reset", "...": "..."}}
```

and the VM resets. After the reboot:

```
wdt-i6300esb &
wdtctl boot-cause
{"src":"wdtctl","event":"boot_cause","boot_cause":"WATCHDOG","boot_raw":"0x1200"}
```

In TETHER's scripted run of these steps (QEMU/KVM nested in WSL2, one run), the bite came 993.9 ms after arming. When the driver was killed right after arming, it still came, at 1002.0 ms: a dead driver doesn't switch off the safety net.

Negative: The boot-cause flag is only visible to a **16-bit** read of `0x0c`; 8-bit and 32-bit reads return 0.

## What you learned
Duration: 2:00

- A config write that returns success hasn't necessarily reached the device with the width you asked for. When an emulated device ignores you, trace what it received before blaming your logic.
- QEMU's i6300esb model only accepts exact-width config writes; this path widened them. The fix is a narrow, checked ECAM write for exactly two registers.
- Widths matter in BAR0 too: 32-bit preloads, 16-bit kick, flag clear and boot-cause read.
- A watchdog driver should never kick by itself, never disarm on exit, and open to one user only.

### Next steps

- TETHER puts this driver under a QNX flight controller. A separate kicker kicks only while the controller is healthy, and HAM restarts the controller when it crashes or hangs. The source, the tests and the result files are in the TETHER repository.
- Read `hw/watchdog/wdt_i6300esb.c` in QEMU: it is short, and it answers most questions about this device.
