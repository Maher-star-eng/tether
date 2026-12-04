# apps/seu-inject

`seu-inject` is TETHER's QNX 8.0 fault sender for `flightctl`.

## One-shot mode

In `once` mode, `seu-inject` opens the `flightctl` QNX name endpoint (`name_open`, default `tether_flightctl`), sends a single 24-byte `struct tether_fault_msg` (`include/tether_fault.h`) via `MsgSend`, closes the connection, and prints one structured JSON Lines event on `stdout` reporting the reply.

`seu-inject` does not validate fault-specific `arg`/`arg2` ranges itself: `flightctl` owns validation (`fc_fault_validate`), so tests can intentionally send out-of-range values to confirm `EINVAL` is returned. For `crash`, `flightctl` replies `EOK` before raising `SIGSEGV`, so `"ok":true` is expected.

### Usage

```
seu-inject once -f crash|hang|overrun|seu -i FAULT_ID [-a ARG] [-b ARG2] [-n NAME]
```

| Option | Default | Meaning |
|---|---|---|
| `-f KIND` | required | Fault kind: `crash` (1), `hang` (2), `overrun` (3), or `seu` (4). |
| `-i FAULT_ID` | required | Non-zero decimal `uint64` fault identifier carried into `flightctl` events. |
| `-a ARG` | `0` | Decimal `uint32` primary argument (`overrun`: duration in ms; `seu`: bit index; `crash`/`hang`: `0`). |
| `-b ARG2` | `0` | Decimal `uint32` secondary argument (`overrun`: extra CPU µs per pass; others: `0`). |
| `-n NAME` | `tether_flightctl` | QNX `name_open` endpoint name. |

### Output line

On both success and `name_open`/`MsgSend` failure, `seu-inject` prints exactly one JSON line to `stdout`:

```json
{"t_mono_ns":N,"src":"seu-inject","event":"FAULT_SENT","fault_id":F,"tier":null,"fault":"crash","fault_code":1,"arg":A,"arg2":B,"ok":true,"errno":0}
```

- `t_mono_ns`: `CLOCK_MONOTONIC` timestamp in nanoseconds taken just before `MsgSend` (or on `name_open` failure).
- `ok`: `true` if `MsgSend` returned `0`, otherwise `false`.
- `errno`: `0` on success, or the `errno` returned by `name_open` or `MsgSend` on failure (for example `ENOENT`, `EINVAL`, `EBUSY`, `ENOSYS`, `ESRCH`).

### Exit codes

- `0`: fault message accepted (`MsgSend` returned `0`, `"ok":true`).
- `1`: `name_open` or `MsgSend` failed (`"ok":false`, JSON line still printed to `stdout`).
- `2`: missing or invalid command-line options (usage printed to `stderr`, no JSON line).

## Build

On the Linux/WSL2 host with QNX SDP 8.0 installed:

```bash
source ~/qnx800/qnxsdp-env.sh
make -C apps/seu-inject
```

## Not implemented yet

The CRaTER-rate schedule mode (YAML configuration + RNG seed, public LRO/CRaTER event rates, using a standard threshold detector only) is not written yet.
