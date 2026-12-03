# drivers/devp-ivshmem

QNX 8.0 resource manager for QEMU `ivshmem-plain` (PCI `1af4:1110`), exposing `/dev/tether0`.

Status: host tests pass (376 checks; 50 of 50 deliberate breakages caught), and the QEMU run passes 11 of 11 steps (`results/devp-qemu.json`, QEMU/KVM nested in WSL2). Design rules: `docs/decisions.md` DEVP-01 and BRIDGE-04.

## Device and transport design

- **PCI ID:** `1af4:1110` (`QEMU-IVSHMEM-01`)
- **BAR0:** 256-byte MMIO register block (`QEMU-IVSHMEM-02`); mapped uncached at start-up solely to read and log the 32-bit `IVPOSITION` register at offset `0x08`, then unmapped.
- **BAR2:** 64-bit prefetchable RAM-backed shared memory (`QEMU-IVSHMEM-03`, 4 MiB default; mapped cached for `TETHER_SHM_MIN` bytes, matching the proven `shm-pingpong` mapping in `ENV-05`).
- **Polling design (`docs/decisions.md` GATE-01):** `ivshmem-plain` has no interrupt (doorbell MSI-X is out of scope). The host writes a seqlocked `struct tether_state` frame into BAR2 every 2 ms (500 Hz) under `hdr.host_seq` (`frame_no = host_seq / 2`) and never waits for the guest. `devp-ivshmem` arms a 1 ms `CLOCK_MONOTONIC` timer pulse (`-P PRIO`, default 50) that polls `hdr.host_seq`, snapshots only new frames ("data-ready by polling"), updates `sync.guest_mono_ns` every tick, and wakes blocked `TETHER_WAIT_FRAME` clients.

## Least privilege (why clients never map BAR2)

No client process (`flightctl`, `tetherctl`, etc.) maps BAR2 physical memory directly. All state reads, command writes, flag updates, and event-ring appends go through `/dev/tether0` devctls. Keeping BAR2 private to `devp-ivshmem` means `flightctl` needs no `PROCMGR_AID_MEM_PHYS` or `PROCMGR_AID_IO` ability and can run unprivileged after dropping abilities.

## Resource manager (`/dev/tether0`)

`devp-ivshmem` runs in the foreground (start with `&` from the boot script) with a single-threaded dispatch loop and no heap allocation after start-up.

```
devp-ivshmem [-u UID] [-g GID] [-m MODE] [-P PRIO] [-v]
```

| Option | Default | Meaning |
|---|---|---|
| `-u UID` | `0` | Owner user ID of `/dev/tether0` |
| `-g GID` | `0` | Owner group ID of `/dev/tether0` |
| `-m MODE` | `0660` | Octal permission bits on `/dev/tether0` |
| `-P PRIO` | `50` | Priority of the 1 ms tick pulse (`1..255`) |
| `-v` | off | Also emit JSON Lines events on stdout |

Lifecycle events (start with `IVPOSITION` and BAR2 phys/size, host appeared/disappeared, host restart, errors) and rate-limited periodic stats (every 10 s: frames, skipped, busy, timeouts) are logged to `slog2` under buffer set `"devp-ivshmem"`. Matching `trace_logf()` user events start at `_NTO_TRACE_USERFIRST + 16` (`+16` start, `+17` host state, `+18` host restart, `+19` periodic stats, `+20` every captured frame, `+21` every `TETHER_PUT_CMD`, `+22` error).

## Devctl interface (`include/tether_devctl.h`)

Command class `_DCMD_MISC`, command numbers `0xB0`–`0xB4`:

| Command | Macro | Access | Payload | Purpose |
|---|---|---|---|---|
| `TETHER_WAIT_FRAME` | `__DIOTF(_DCMD_MISC, 0xB0, struct tether_wait_resp)` | `_IO_FLAG_RD` | `struct tether_wait_req` in / `struct tether_wait_resp` out (`union tether_wait_io`, ≥ 88 B) | Return the cached frame if one is present and `frame_no != last_frame` (handles host restart when frame numbers restart from 1), else block up to `timeout_us` (`0` → `EAGAIN`, timeout → `ETIMEDOUT`, full waiter table → `EBUSY`) |
| `TETHER_PUT_CMD` | `__DIOT(_DCMD_MISC, 0xB1, struct tether_cmd)` | `_IO_FLAG_WR` | `struct tether_cmd` (32 B) | Write seqlocked actuator command to BAR2, advancing `hdr.guest_seq` by 2 (replaces the plan's `TETHER_RING` in polling mode); stamps `guest_mono_ns` if 0; no range validation (host ESC validates, `BRIDGE-03`) |
| `TETHER_SET_FLAGS` | `__DIOT(_DCMD_MISC, 0xB2, uint32_t)` | `_IO_FLAG_WR` | `uint32_t` | Atomically write `hdr.flags` (only `TETHER_FLAG_SAFE_STATE_REQ` bit 0 allowed; other bits → `EINVAL`; guest is sole writer, `BRIDGE-02`) |
| `TETHER_EVENT` | `__DIOT(_DCMD_MISC, 0xB3, char[512])` | `_IO_FLAG_WR` | Text bytes up to first NUL or end of payload (1..511 B, no `'\n'`; 512 B without NUL → `EINVAL`) | Append one newline-delimited record to `tether_evring` (`EAGAIN` if ring full) |
| `TETHER_GET_STATS` | `__DIOF(_DCMD_MISC, 0xB4, struct tether_stats)` | `_IO_FLAG_RD` | `struct tether_stats` (248 B) | Return ticks, frames, skipped, busy, restarts, timeouts, cmds, evring counters, max tick lateness, max interarrival, and 16-bin (250 µs) interarrival histogram |

A guest CLI exercising all devctls plus a data-driven echo benchmark (`tetherctl echo`) compatible with `tools/killtest/shm_pingpong.py --period-us 2000` lives in `tools/tetherctl/`.

## Event-ring protocol (`BRIDGE-04`)

`struct tether_evring` (`TETHER_OFF_EVRING = 0x1000`, `TETHER_EVRING_SIZE = 64 KiB`) carries guest JSONL events to the host so they survive guest resets:

- `head` (guest-written) and `tail` (host-written) are free-running `uint32_t` **byte** counters.
- Used bytes = `(uint32_t)(head - tail)` (mod 2^32), always `<= TETHER_EVRING_SIZE`.
- Logical byte `k` lives at `buf[k % TETHER_EVRING_SIZE]`.
- **Guest (producer):** reads `tail` with `__ATOMIC_ACQUIRE`, checks `TETHER_EVRING_SIZE - used >= len + 1`, copies `text` and trailing `'\n'` with wrap-around, then publishes `head + len + 1` with `__ATOMIC_RELEASE`. A record is written whole or not at all; insufficient space returns `-EAGAIN` and increments `evring_drops`.
- **Host (consumer):** loads `head` with acquire semantics, consumes up to `head`, then stores the new `tail`.
- On start-up, `bridge_core_init()` continues from the existing `head`; if `(uint32_t)(head - tail) > TETHER_EVRING_SIZE` (corrupt), it resets `head = tail` and increments `evring_resets`.

## Waiter table, unblock, and OCB close handling

Up to `BRIDGE_MAX_WAITERS` (8) clients may block concurrently in `TETHER_WAIT_FRAME`:

- **Blocking:** when no cached frame with `frame_no != last_frame` is available (no frame yet, or `frame_no == last_frame`) and `timeout_us > 0`, `io_devctl` records `(ctp->rcvid, last_frame, deadline)` in `bridge_core` and `(ctp->rcvid, ocb)` in a parallel fixed-size table, then returns `_RESMGR_NOREPLY`. Using `!=` rather than `>` ensures a caller holding an older, higher `last_frame` gets the new frame immediately after a host restart (when frame numbers restart from 1), with `skipped_since_last == 0`.
- **Deferred reply:** on each 1 ms tick, `tick_handler` polls BAR2 and collects ready or expired waiters. Ready waiters receive a two-part `MsgReplyv(rcvid, EOK, iov, 2)` carrying `struct _io_devctl_reply` followed immediately by `struct tether_wait_resp`; expired waiters receive `MsgError(rcvid, ETIMEDOUT)`.
- **Client signalled or killed (HAM restarts):** `io_funcs.unblock` calls `iofunc_unblock_default()`, verifies `_NTO_MI_UNBLOCK_REQ` via `MsgInfo(ctp->rcvid, &info)`, removes `ctp->rcvid` from the waiter table, and calls `MsgError(ctp->rcvid, EINTR)`.
- **OCB closed:** `io_funcs.close_ocb` removes any remaining waiters associated with the closing `ocb`, replies `MsgError(rcvid, EBADF)`, and delegates to `iofunc_close_ocb_default()`.
- **SIGTERM:** the driver disarms and deletes the timer, unblocks any lingering waiters with `EINTR`, detaches `/dev/tether0`, and exits cleanly without modifying shared memory.

## QNX SDP 8.0 headers, libraries, and APIs

- `<pci/pci.h>` (`-lpci`): `pci_device_find`, `pci_device_attach`, `pci_device_read_ba`, `pci_device_detach`, `pci_strerror`, `PCI_BUS`, `PCI_DEV`, `PCI_FUNC`
- `<sys/mman.h>`: `mmap_device_memory`, `munmap_device_memory`, `PROT_NOCACHE`
- `<sys/neutrino.h>`: `ThreadCtl(_NTO_TCTL_IO, 0)`, `MsgReplyv`, `MsgError`, `MsgInfo`, `ConnectDetach`, `rcvid_t`, `_NTO_MI_UNBLOCK_REQ`
- `<sys/types.h>`, `<unistd.h>`: `iov_t`, `SETIOV`
- `<sys/siginfo.h>`, `<time.h>`: `SIGEV_PULSE_INIT`, `timer_create`, `timer_settime`, `timer_delete`, `clock_gettime`, `CLOCK_MONOTONIC`, `TIMER_ABSTIME`
- `<sys/iofunc.h>`, `<sys/dispatch.h>`, `<devctl.h>`: `dispatch_create`, `dispatch_context_alloc`, `dispatch_block`, `dispatch_handler`, `dispatch_context_free`, `dispatch_destroy`, `pulse_attach`, `pulse_detach`, `MSG_FLAG_ALLOC_PULSE`, `message_connect`, `MSG_FLAG_SIDE_CHANNEL`, `iofunc_func_init`, `iofunc_attr_init`, `iofunc_devctl_default`, `iofunc_unblock_default`, `iofunc_close_ocb_default`, `resmgr_attach`, `resmgr_detach`, `_DEVCTL_DATA`, `_RESMGR_PTR`, `_RESMGR_NOREPLY`, `_RESMGR_DEFAULT`, `struct _io_devctl_reply`
- `<sys/slog2.h>` (`-lslog2`): `slog2_register`, `slog2f`
- `<sys/trace.h>`: `trace_logf`, `_NTO_TRACE_USERFIRST`

## Building and testing

QNX target binaries (inside WSL2 with QNX SDP 8.0.6):

```bash
source ~/qnx800/qnxsdp-env.sh && make -C drivers/devp-ivshmem
source ~/qnx800/qnxsdp-env.sh && make -C tools/tetherctl
```

Host unit tests (no QNX SDP or QEMU required):

```bash
make -C drivers/devp-ivshmem/test check
```

Or run the full host test suite via `scripts/test-host.sh`.
