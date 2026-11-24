<!-- Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 -->
# host/dashboard

Offline, read-only 1920x1080 safety & telemetry scope for TETHER (Plan B7 / MVP item B11).

## Architecture

`dashboard.py` runs as a **separate host process** from `sim_bridge.py` so HTTP/JSON/UI work never contends for the GIL in the 1 kHz physics and ESC safety loop, and works identically whether the guest is `fake_flightctl.py` or QNX 8.0 in QEMU.

It consumes two strictly read-only inputs:
1. **Shared-memory file (`--shm`)** — opened `"rb"` and mapped with `mmap.ACCESS_READ`. Seqlocked `tether_state` and `tether_cmd` blocks are unpacked via `struct.unpack_from` using the formats and offsets from `host/bridge/abi.py` (never writing to shared memory).
2. **JSON Lines event log (`--log`)** — followed like `tail -F` (waits if missing, buffers partial trailing lines until `\n`, restarts from byte `0` on truncation or file replacement, and counts/skips malformed lines).

## Usage

Launch automatically alongside `sim_bridge.py`:

```bash
python3 host/sim/sim_bridge.py \
    --fake-guest --guest-args "--stall-at 5 --stall-ms 7000" \
    --fake-wdt-ms 300 \
    --dashboard 8765 --open-browser
```

Or run standalone against an existing shared-memory file and JSONL event log:

```bash
python3 host/dashboard/dashboard.py --shm /dev/shm/tether --log /tmp/bridge.jsonl --port 8765
```

By default `dashboard.py` binds `127.0.0.1` only and refuses non-loopback `--host` values unless `--allow-remote` is passed explicitly.

## HTTP & SSE Endpoints

- `GET /` (default `1920x1080` layout) and `GET /?layout=compact` (`1280x1080` side-pane layout showing the full `CONTEXT` honesty label, optional reset banner, scope, compact Last Fault card, and the 4 safety counters without histogram/event feed).
- `GET /static/{index.html,app.js,style.css}` — whitelisted static assets (`Cache-Control: no-store`, zero external dependencies).
- `GET /api/snapshot` — current sampler/log status (including `state_read_failures` and `cmd_read_failures`; failed `tether_cmd` seqlock reads record `null` rather than `0`), server-computed `derived` state (current ESC mode, `mode_history`, `last_fault` recovery timings, `last_reset` banner), latest `STATS`, last 200 non-`STATS` events, and the 10 s trace window.
- `GET /stream` — Server-Sent Events (`trace` batches at ~30–40 Hz, live `event` records including `STATS`, and 1 Hz `status` updates).

## Tests

`test_dashboard.py` uses only the Python standard library (no `mujoco` needed):

```bash
python3 -m unittest discover -s host/dashboard -p "test_*.py" -v
```
