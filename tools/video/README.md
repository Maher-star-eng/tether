<!-- Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 -->
# tools/video

Offscreen, privacy-safe demo video recorder for TETHER (`drone.mp4`, `dashboard.mp4`, and `combined.mp4`).

## How It Works

No desktop screen capture is used:
1. **Trajectory (`sim_bridge.py --record-traj`)**: `sim_bridge.py` logs `(sim_time_ns, t_mono_ns, qpos, motors_applied, mode)` every `4 ms` of simulation time.
2. **Headless Dashboard (`cdp.py`)**: Launches two isolated headless Chrome/Edge processes (`--user-data-dir` in temporary directories deleted on exit) at exact `1920x1080` (`/`) and `1280x1080` (`/?layout=compact`) viewports via a zero-dependency RFC 6455 + Chrome DevTools Protocol (`Page.startScreencast` + `Page.screencastFrameAck`) client, streaming JPEGs directly to disk with `time.perf_counter_ns()` timestamps.
3. **Offscreen Drone (`render_drone.py`)**: Loads `host/sim/quad.xml` via `mujoco.MjSpec`, adds a procedural gradient skybox, raises `offwidth/offheight` at runtime, and renders each shared wall-clock output timestamp (`t_mono_ns`) with `mujoco.Renderer` (`1920x1080` `"wide"` closer camera for `drone.mp4`, and `640x1080` `"combined"` framing for the left pane of `combined.mp4`).
4. **Shared Timeline (`record_demo.py`)**: Aligns all three MP4 outputs frame-for-frame on `[t_start, t_end]` (`time.perf_counter_ns()`) and writes `manifest.json` with relative output filenames, per-capture `unique_fps`, and exact video offsets (`0:12.4`) for every ESC mode transition.

## Dependencies

- `mujoco==4.0.1` and `numpy` (`host/requirements.txt`)
- Headless Chrome, Chromium, or Microsoft Edge
- `ffmpeg` discovered in order: `$FFMPEG` -> `ffmpeg` on `PATH` -> `imageio_ffmpeg.get_ffmpeg_exe()` (`pip install -r host/requirements-video.txt`)

## Usage

The submission video shows the real system: run the scripted demo, then render that run.

```bash
python3 tools/demo/run_demo_qemu.py          # QNX in QEMU; keeps results/raw/kh-<tag>-{log,traj}.jsonl
python3 tools/video/record_demo.py --from-run results/raw/kh-demo-qemu-N-log.jsonl results/raw/kh-demo-qemu-N-traj.jsonl
```

`--from-run` replays the recorded plant states and events into the dashboard in real time (`replay_run.py`; nothing is simulated again), labels the clips "QNX 8.0 in QEMU/KVM nested in WSL2 (replay of a recorded run)" and writes the 7 steps' video offsets into `manifest.json` (`demo_steps`). The dashboard is a re-rendering of the recorded run, not a screen capture made while it ran.

`--emulation` runs a host-only fake guest (no QEMU) to test this tool. Its clips are not footage of the system.

```bash
python3 tools/video/record_demo.py --emulation
```

Custom run:

```bash
python3 tools/video/record_demo.py --emulation \
    --out build/video/demo \
    --seconds 30 --stall-at 8 --stall-for 7 --fake-wdt-ms 300 --guest-delay 4 \
    --fps 30
```

## Tests

```bash
python3 -m unittest discover -s tools/video -p "test_*.py" -v
```
