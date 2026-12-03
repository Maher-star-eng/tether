# drivers/wdt-i6300esb

QNX 8.0 resource manager for the Intel 6300ESB hardware watchdog as emulated by QEMU (`-device i6300esb`), exposing `/dev/wdt0`.

Status: host tests pass, and the QEMU run passes 11 of 11 steps (`results/wdt-qemu.json`, QEMU/KVM nested in WSL2). Design rules: `docs/decisions.md` WDT-01.

## Device

- **PCI ID:** `8086:25ab` (`ESB_PCI_VENDOR`:`ESB_PCI_DEVICE`, `docs/decisions.md` QEMU-WDT-01)
- **BAR0:** 16-byte MMIO register block (`0x00` timer1 preload, `0x04` timer2 preload, `0x08` GINTSR, `0x0c` reload; QEMU-WDT-02, -05)
- **PCI config registers:** `0x60` CONFIG (16-bit) and `0x68` LOCK (8-bit) (QEMU-WDT-03, -04)

## Resource manager (`/dev/wdt0`)

`wdt-i6300esb` runs in the foreground (start with `&` from the boot script) and attaches `/dev/wdt0` with a single-threaded dispatch loop.

```
wdt-i6300esb [-u UID] [-g GID] [-m MODE] [-v]
```

| Option | Default | Meaning |
|---|---|---|
| `-u UID` | `0` | Owner user ID of `/dev/wdt0` |
| `-g GID` | `0` | Owner group ID of `/dev/wdt0` |
| `-m MODE` | `0600` | Octal permission bits on `/dev/wdt0` (enforced by `iofunc_open_default`) |
| `-v` | off | Also print JSON Lines events (`{"t_mono_ns":...,"src":"wdt-i6300esb","event":"...",...}`) to stdout |

All lifecycle events, timeout changes, enable/disable transitions, errors, and rate-limited kicks (first kick after enable, then at most once every 10 s) are logged to `slog2` under buffer set `"wdt-i6300esb"`. Matching `trace_logf()` user events (starting at `_NTO_TRACE_USERFIRST`) are emitted for System Profiler alignment, with every kick traced.

## Devctl interface (`include/tether_devctl.h`)

Command class `_DCMD_MISC`, command numbers `0xA0`–`0xA5`:

| Command | Macro | Access | Payload | Purpose |
|---|---|---|---|---|
| `WDT_SET_TIMEOUT` | `__DIOTF(_DCMD_MISC, 0xA0, struct wdt_timeout)` | `O_RDWR` / write | `struct wdt_timeout` | Validate and program stage-1 and stage-2 timeouts (µs in; rounded-up ns and scale out) |
| `WDT_KICK` | `__DION(_DCMD_MISC, 0xA1)` | `O_RDWR` / write | none | Issue the hardware unlock + reload sequence |
| `WDT_GET_STATUS` | `__DIOF(_DCMD_MISC, 0xA2, struct wdt_status)` | `O_RDONLY` / read | `struct wdt_status` | Return driver-tracked armed state, timeouts, preloads, kick counters, timestamps, and cached boot cause |
| `WDT_GET_BOOT_CAUSE` | `__DIOF(_DCMD_MISC, 0xA3, struct wdt_boot_cause)` | `O_RDONLY` / read | `struct wdt_boot_cause` | Return the cached boot cause (`WDT_BOOT_NORMAL` or `WDT_BOOT_WATCHDOG`) and raw `0x0c` value |
| `WDT_ENABLE` | `__DION(_DCMD_MISC, 0xA4)` | `O_RDWR` / write | none | Arm the watchdog (`EINVAL` if no timeout has been set) |
| `WDT_DISABLE` | `__DION(_DCMD_MISC, 0xA5)` | `O_RDWR` / write | none | Disarm the watchdog |

State-changing commands require `_IO_FLAG_WR` on the open descriptor (`EBADF` otherwise); read-only queries require `_IO_FLAG_RD`. A guest CLI for exercising every command is in `tools/wdtctl/`.

## Design rules

- **Driver-tracked state instead of hardware read-back:** QEMU's i6300esb model does not store what its CONFIG (`0x60`) and LOCK (`0x68`) handlers accept, so reading those registers back always returns reset defaults (`docs/decisions.md` QEMU-WDT-03, -04, ENV-06). `wdt_core` tracks `armed`, `scale`, preloads, and timeouts itself.
- **No autonomous kicking:** the driver never kicks on its own. It kicks only in response to `WDT_KICK` from a client; health-gated kicking is owned by the separate `kicker` process.
- **No disable on start-up, SIGTERM, or exit:** start-up leaves the hardware enable state untouched, and termination exits without disarming the hardware so the watchdog continues protecting the system if the driver dies. `WDT_KICK` always writes the hardware kick even if a restarted driver instance reports `armed = 0`.
- **Boot cause read once, then cleared:** at start-up `wdt_core_init()` performs a 16-bit read of MMIO `0x0c` (`0x1200` after a watchdog reset), caches the result for the driver's lifetime, and clears the hardware flag (`0x200` after unlock). Because the flag survives VM resets (QEMU-WDT-08), clearing it at start-up keeps the next boot's report honest.
- **Never sets the LOCK bit:** bit 0 of `0x68` (nowayout) is never written (`esb_enable()` enforces this; verified across all host tests).
- **Exact-width ECAM config writes (ENV-06):** config reads go through the PCI server (`pci_device_cfg_rd8/16`), while writes to CONFIG (`0x60`, 16-bit) and LOCK (`0x68`, 8-bit) go through the device's mapped 4 KB ECAM page (`drivers/common/pcimap.c`). QEMU's i6300esb model only accepts exact-width config writes; this path widened them (`docs/decisions.md` ENV-06).

## QNX SDP 8.0 headers, libraries, and APIs

- `<pci/pci.h>` (`-lpci`): `pci_device_find`, `pci_device_attach`, `pci_device_read_ba`, `pci_device_cfg_rd8`, `pci_device_cfg_rd16`, `pci_device_cfg_rd32`, `pci_device_detach`, `pci_strerror`
- `<sys/mman.h>`: `mmap_device_memory`, `munmap_device_memory`, `PROT_NOCACHE`
- `<sys/neutrino.h>`: `ThreadCtl(_NTO_TCTL_IO, 0)`
- `<sys/dispatch.h>`, `<sys/iofunc.h>`, `<sys/resmgr.h>`, `<devctl.h>`: `dispatch_create`, `dispatch_context_alloc`, `dispatch_block`, `dispatch_handler`, `dispatch_context_free`, `dispatch_destroy`, `iofunc_func_init`, `iofunc_attr_init`, `iofunc_devctl_default`, `resmgr_attach`, `resmgr_detach`, `_DEVCTL_DATA`, `_RESMGR_PTR`
- `<sys/slog2.h>` (`-lslog2`): `slog2_register`, `slog2f`
- `<sys/trace.h>`: `trace_logf`, `_NTO_TRACE_USERFIRST`

## Building and testing

QNX target binary (inside WSL2 with QNX SDP 8.0.6):

```bash
source ~/qnx800/qnxsdp-env.sh && make -C drivers/wdt-i6300esb
source ~/qnx800/qnxsdp-env.sh && make -C tools/wdtctl
```

Host unit tests (no QNX SDP or QEMU required):

```bash
make -C drivers/wdt-i6300esb/test check
```

Or run the full host test suite via `scripts/test-host.sh`.
