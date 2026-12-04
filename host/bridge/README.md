<!-- Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 -->
# host/bridge

Host side of the shared-memory bridge (`/dev/shm/tether`) with the Python ABI mirror of
`include/tether_bridge.h` (ABI version 1).

## Modules

- `abi.py` — layout constants, `State` / `Cmd` / `EvringRead` dataclasses, and `Bridge` seqlocked
  state/command accessors plus the guest-to-host event ring reader and producer.
- `test_abi.py` — compiles `test/abi_tool.c` and `test/test_seqlock.c` against
  `include/tether_bridge.h` to check offsets/sizes byte for byte and tests the seqlock and event ring.

## Event Ring (`read_events` / `write_event`, `docs/decisions.md` BRIDGE-04)

`struct tether_evring` sits at `OFF_EVRING` (`0x1000`):

- `head` (`uint32` at `EVRING_HEAD_OFF = OFF_EVRING + 0`) is written **only by the guest**.
- `tail` (`uint32` at `EVRING_TAIL_OFF = OFF_EVRING + 4`) is written **only by the host**.
- `buf` (`EVRING_SIZE = 64 KiB` starting at `EVRING_BUF_OFF = OFF_EVRING + 8`) stores logical byte `k`
  at `buf[k % EVRING_SIZE]`.
- `head` and `tail` are free-running `uint32` byte counters; `used = (head - tail) & 0xFFFFFFFF`
  never exceeds `EVRING_SIZE`.
- Each record is 1..511 (`EVENT_MAX_LEN`) bytes of text containing no `'\n'`, terminated by `'\n'`.

### `Bridge.read_events() -> EvringRead` (host consumer)
- Reads `head` and `tail`; never writes `head` or `buf`.
- Returns `EvringRead(records, resynced, skipped_bytes)`. Each entry in `records` is `bytes` without
  its trailing `b'\n'`; empty records (consecutive newlines) are dropped silently.
- Advances `tail` only up to and including the last `'\n'`, leaving any trailing bytes without `'\n'`
  unconsumed.
- Corruption handling:
  - `used > EVRING_SIZE`: sets `tail = head` and returns `resynced=True, skipped_bytes=0`.
  - `used == EVRING_SIZE` with no `'\n'` at all: sets `tail = head` and returns
    `resynced=True, skipped_bytes=EVRING_SIZE`.

### `Bridge.write_event(text: bytes) -> bool` (guest producer, for tests / `fake_flightctl.py`)
- Mirrors `bridge_core_event()` in `drivers/devp-ivshmem/bridge_core.c`.
- Raises `ValueError` if `len(text) == 0`, `len(text) > EVENT_MAX_LEN` (511), or `b'\n' in text`.
- If `used > EVRING_SIZE`, resets `head = tail` before checking free space.
- If `EVRING_SIZE - used < len(text) + 1`, returns `False` without writing to `buf` or `head`.
- Otherwise writes `text + b'\n'` (wrapping across the end of `buf`) and stores the new `head` last.
  Never writes `tail`.

```bash
python3 -m unittest discover -s host/bridge -p "test_*.py" -v
```
