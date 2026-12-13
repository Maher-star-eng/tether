# TETHER fault campaign

Run from the repository root on the WSL2 host with nested KVM, the built DEMO-01 image in `build/image`, and the repository MuJoCo virtual environment. The default run shuffles 250 crashes, 250 hangs, 250 overruns and 250 whole-guest stalls. [CAMP-01 and the timing decisions](../../docs/decisions.md)

```sh
.venv/bin/python tools/campaign/run_campaign_qemu.py -n 1000 --seed 42
```

To continue that run after a stop, use the same count and seed.

```sh
.venv/bin/python tools/campaign/run_campaign_qemu.py -n 1000 --seed 42 --resume
```

`-n` accepts positive multiples of four and defaults to 1000. The default seed is 1. Set `TETHER_IMAGE_DIR` for another built image and `--sdp-version` to the version used to build it (default 8.0.6). QEMU and MuJoCo versions are read on the host. The live run uses the repository's pinned simulator environment. [Versions](../../VERSIONS.md)

### During the run

The runner boots a private copy of the image and starts the drivers, HAM, kicker and controller through the guest serial console. The DEMO plant runs continuously at its usual pace across guest resets. It reads the event ring, timestamps the guest records, applies clock sync and owns the QMP connection. After each boot the runner starts the guest flight stack again. The stall command runs inside QNX.

Before injecting another fault, the runner requires five seconds of GUEST trajectory samples within 0.10 m of (0, 0, 1) and below 5° tilt. A departure or a sample gap over 100 ms restarts the hold. Following a successful recovery the hold starts at the later of recovery and return to hover.

A fault has 30 s from the command for tiers 1–2 and 120 s for tier 3. A late return permits the next fault after spacing and leaves the original failure in the count. A guest that fails to return within 300 s stops the run. After a reset the runner watches for the serial boot banner. Fresh controller commands establish continued guest availability while the runner waits for hover.

### Evidence and resume

- `results/raw/campaign-42.jsonl` contains one durable line per fault, including failures. Each line records the schedule slot, command, host timestamps, checks, observed endpoints, relevant events and diagnostics. The `session` field names the directory under `results/raw/` containing that invocation's event and trajectory log.
- A small `.pending` file reserves the next ID before the serial write. On resume the runner checks the journal against the schedule, retains completed rows and recovers available evidence for an interrupted slot. If delivery or observation is uncertain, that slot counts as a failure. The next injection uses the next ID. This includes interruption between reservation and delivery. Resume starts a fresh VM and establishes hover.
- `results/campaign-1000.json` contains counts, endpoint distributions, failure bounds, escalations, VM stalls and guest pauses. Short runs use `results/campaign-<n>.json`. A partial summary reports its completed count and stop reason. A completed journal can regenerate its summary without booting QEMU. Exit status 0 requires every scheduled fault to pass.

### Reading the endpoints

All three endpoint distributions use milliseconds on the **host monotonic clock**. The origin is the serial command write. Guest events use the simulator's host read time. Raw ring evidence also retains QNX timestamps and available sync conversions.

| Endpoint | Measurement |
| --- | --- |
| Detection | Command to kicker CTL_DIED, HANG or OVERRUN, or to QMP WATCHDOG for a stall |
| Reaction | Detection to ESC SAFE. For a stall, the endpoint is SAFE entry or upgrade to `qmp_watchdog` within 300 ms of WATCHDOG. A signed negative value for a process fault means the ESC entered SAFE before the kicker logged detection. |
| Recovery | Detection to kicker RECOVERED for the replacement controller, or to the first GUEST sample within 0.10 m of the target after a tier-3 ground re-arm |

A crash with RECOVERED within the 300 ms staleness window and no SAFE entry has reaction status **no SAFE needed** and a null duration. Each endpoint's `n` counts observed values, including available measurements from failed faults. Percentiles use nearest rank. Class failure bounds use all attempted slots, literal `3/n` for zero failures and a one-sided 95% Clopper–Pearson upper limit otherwise. An unattempted class has a null bound.

The simulator reduces its per-step trace in batches throughout the run. Flags retain their timestamps, lengths and clocks. Command gaps of at least five host steps are labelled `fault_gap`, `bite_reboot` or `guest_pause`. A gap spanning a reset has separate guest timestamps on either side and a null guest duration. EVID-02 flags stay in the sample.

### Offline tests

```sh
python -m unittest discover -s tools/campaign -p "test_*.py"
```

The tests use synthetic events, recorded DEMO/KH evidence, temporary journals and a simulated host clock.

## Creep faults and a class mix (SOFIE-04)

`--mix class=count,...` replaces the equal four-class mix, and may also use `creep-overrun` and `creep-stall` (see `apps/seu-inject`). Each creep fault's ramp is drawn uniformly from 2 to 6 s from the seed and the fault number, and recorded as `ramp_ms`. A mix run writes `results/campaign-mix-<n>-<seed>.json`. A creep stall passes when the bite comes between ramp + 0.5 s and ramp + 1.5 s after the command; its other rules are those of a stall, and a creep overrun is judged as an overrun.
