#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Offscreen MuJoCo quadrotor trajectory renderer + ffmpeg rawvideo encoder.

Renders one RGB frame per requested wall-clock timestamp (t_mono_ns) from a recorded
sim_bridge trajectory using mujoco.Renderer, a render-time procedural gradient skybox
added via mujoco.MjSpec, and preset fixed free cameras, piping rgb24 frames directly
into ffmpeg stdin.

MuJoCo 4.0.1 documentation references:
  1. Procedural Model Editing (`doc/python.rst`, section `Model editing`,
     https://mujoco.readthedocs.io/en/stable/python.html#pymodeledit,
     `doc/programming/modeledit.rst`, https://mujoco.readthedocs.io/en/stable/programming/modeledit.html,
     and `doc/XMLreference.rst`, section `asset/texture`,
     https://mujoco.readthedocs.io/en/stable/XMLreference.html#asset-texture):
     `spec = mujoco.MjSpec.from_file(path)` loads `quad.xml` into a mutable spec;
     `spec.add_texture(name="skybox", type=mujoco.mjtTexture.mjTEXTURE_SKYBOX,
     builtin=mujoco.mjtBuiltin.mjBUILTIN_GRADIENT, rgb1=..., rgb2=..., width=..., height=...)`
     adds a procedural gradient skybox at render time before `spec.compile()`, without
     modifying `host/sim/quad.xml`.
  2. Offscreen Framebuffer Sizing (`doc/XMLreference.rst#visual-global` and
     `doc/python.rst#pyrender`): `spec.visual.global_.offwidth/offheight` (and
     `model.vis.global_.offwidth/offheight`) are raised to at least `(width, height)`
     prior to instantiating `mujoco.Renderer`.
"""
from __future__ import annotations

import argparse
import bisect
from collections.abc import Sequence
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Any

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]

_HERE = Path(__file__).resolve().parent
REPO_ROOT: Path = _HERE.parents[1]
DEFAULT_QUAD_XML: Path = REPO_ROOT / "host" / "sim" / "quad.xml"

# Render-time procedural gradient skybox (light blue-grey zenith -> near-white horizon).
SKYBOX_RGB1: tuple[float, float, float] = (0.72, 0.81, 0.90)
SKYBOX_RGB2: tuple[float, float, float] = (0.96, 0.97, 0.99)
SKYBOX_SIZE: int = 512

# Closer camera preset for standalone 1920x1080 drone.mp4.
# Tuned by Claude from rendered stills: hover at 1 m sits ~20% from the top, the landed drone
# ~80% down with its shadow in view.
WIDE_CAM_LOOKAT: tuple[float, float, float] = (0.0, 0.0, 0.55)
WIDE_CAM_DISTANCE: float = 1.9
WIDE_CAM_ELEVATION_DEG: float = -6.0
WIDE_CAM_AZIMUTH_DEG: float = 135.0

# Wider portrait-friendly preset for 640x1080 left pane of combined.mp4.
COMBINED_CAM_LOOKAT: tuple[float, float, float] = (0.0, 0.0, 0.55)
COMBINED_CAM_DISTANCE: float = 3.0
COMBINED_CAM_ELEVATION_DEG: float = -12.0
COMBINED_CAM_AZIMUTH_DEG: float = 135.0

# Default camera aliases (wide 16:9 preset).
CAM_LOOKAT: tuple[float, float, float] = WIDE_CAM_LOOKAT
CAM_DISTANCE: float = WIDE_CAM_DISTANCE
CAM_ELEVATION_DEG: float = WIDE_CAM_ELEVATION_DEG
CAM_AZIMUTH_DEG: float = WIDE_CAM_AZIMUTH_DEG

CAMERA_PRESETS: dict[str, dict[str, Any]] = {
    "wide": {
        "lookat": WIDE_CAM_LOOKAT,
        "distance": WIDE_CAM_DISTANCE,
        "elevation_deg": WIDE_CAM_ELEVATION_DEG,
        "azimuth_deg": WIDE_CAM_AZIMUTH_DEG,
    },
    "combined": {
        "lookat": COMBINED_CAM_LOOKAT,
        "distance": COMBINED_CAM_DISTANCE,
        "elevation_deg": COMBINED_CAM_ELEVATION_DEG,
        "azimuth_deg": COMBINED_CAM_AZIMUTH_DEG,
    },
}


def _which(cmd: str) -> str | None:
    return shutil.which(cmd)


def _isfile(path: str) -> bool:
    return os.path.isfile(path)


def _imageio_ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        return str(exe) if exe else None
    except Exception:
        return None


def find_ffmpeg() -> str | None:
    """Locate an ffmpeg binary in strict priority order:
      1. $FFMPEG environment variable
      2. `ffmpeg` on PATH
      3. `imageio_ffmpeg.get_ffmpeg_exe()` if importable
    """
    env_val = os.environ.get("FFMPEG", "").strip()
    if env_val:
        if _isfile(env_val):
            return env_val
        resolved = _which(env_val)
        if resolved:
            return resolved

    on_path = _which("ffmpeg")
    if on_path:
        return on_path

    from_pkg = _imageio_ffmpeg_exe()
    if from_pkg:
        return from_pkg

    return None


def require_ffmpeg() -> str:
    exe = find_ffmpeg()
    if exe is None:
        raise RuntimeError(
            "No ffmpeg encoder found ($FFMPEG, PATH, or imageio_ffmpeg). "
            "Install `pip install -r host/requirements-video.txt`, install system ffmpeg, "
            "or set the FFMPEG environment variable to the binary path."
        )
    return exe


def ffmpeg_version_line(ffmpeg_bin: str) -> str:
    try:
        cp = subprocess.run(
            [ffmpeg_bin, "-version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        first = (cp.stdout or cp.stderr or "").splitlines()
        return first[0].strip() if first else "unknown"
    except OSError:
        return "unknown"


def load_trajectory(traj_path: str | Path) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    with open(traj_path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            rec = json.loads(s)
            if isinstance(rec, dict) and "t_mono_ns" in rec and "qpos" in rec:
                samples.append(rec)
    if not samples:
        raise ValueError(f"trajectory file {traj_path} contains no valid samples")
    samples.sort(key=lambda r: int(r["t_mono_ns"]))
    return samples


def find_nearest_sample_index(sample_times_ns: Sequence[int], target_ns: int) -> int:
    """Return index of sample nearest to `target_ns` (clamped at start and end)."""
    n = len(sample_times_ns)
    if n == 0:
        raise ValueError("sample_times_ns must not be empty")
    idx = bisect.bisect_left(sample_times_ns, target_ns)
    if idx <= 0:
        return 0
    if idx >= n:
        return n - 1
    before_t = sample_times_ns[idx - 1]
    after_t = sample_times_ns[idx]
    if (target_ns - before_t) <= (after_t - target_ns):
        return idx - 1
    return idx


def select_nearest_sample(
    samples: Sequence[dict[str, Any]],
    target_ns: int,
    sample_times_ns: Sequence[int] | None = None,
) -> dict[str, Any]:
    if not samples:
        raise ValueError("samples must not be empty")
    times = (
        [int(s["t_mono_ns"]) for s in samples]
        if sample_times_ns is None
        else sample_times_ns
    )
    idx = find_nearest_sample_index(times, target_ns)
    return samples[idx]


def prepare_offscreen_model(
    xml_path: str | Path = DEFAULT_QUAD_XML,
    *,
    width: int,
    height: int,
) -> Any:
    """Load `quad.xml` via MjSpec, add a procedural gradient skybox, size offscreen buffers,
    and compile to an `MjModel` without touching `quad.xml`.
    """
    if mujoco is None:
        raise RuntimeError("mujoco Python package is required for render_drone")

    spec = mujoco.MjSpec.from_file(str(xml_path))
    spec.add_texture(
        name="render_skybox",
        type=mujoco.mjtTexture.mjTEXTURE_SKYBOX,
        builtin=mujoco.mjtBuiltin.mjBUILTIN_GRADIENT,
        rgb1=list(SKYBOX_RGB1),
        rgb2=list(SKYBOX_RGB2),
        width=SKYBOX_SIZE,
        height=SKYBOX_SIZE,
    )
    spec.visual.global_.offwidth = max(int(spec.visual.global_.offwidth), int(width))
    spec.visual.global_.offheight = max(int(spec.visual.global_.offheight), int(height))

    model = spec.compile()
    model.vis.global_.offwidth = max(int(model.vis.global_.offwidth), int(width))
    model.vis.global_.offheight = max(int(model.vis.global_.offheight), int(height))
    return model


def make_fixed_free_camera(preset: str = "wide") -> Any:
    if preset not in CAMERA_PRESETS:
        raise ValueError(f"unknown camera preset {preset!r}; expected one of {sorted(CAMERA_PRESETS)}")
    cfg = CAMERA_PRESETS[preset]
    lookat = cfg["lookat"]

    cam = mujoco.MjvCamera()
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.lookat[0] = float(lookat[0])
    cam.lookat[1] = float(lookat[1])
    cam.lookat[2] = float(lookat[2])
    cam.distance = float(cfg["distance"])
    cam.elevation = float(cfg["elevation_deg"])
    cam.azimuth = float(cfg["azimuth_deg"])
    return cam


def render_states_rgb(
    qpos_list: Sequence[Sequence[float]],
    *,
    width: int,
    height: int,
    camera_preset: str = "wide",
    xml_path: str | Path = DEFAULT_QUAD_XML,
) -> list[Any]:
    """Render a list of 7-element root free-joint `qpos` vectors to `(H, W, 3)` uint8 arrays."""
    model = prepare_offscreen_model(xml_path, width=width, height=height)
    data = mujoco.MjData(model)
    cam = make_fixed_free_camera(camera_preset)
    frames: list[Any] = []

    with mujoco.Renderer(model, height=int(height), width=int(width)) as renderer:
        root_qpos = data.joint("root").qpos
        for qpos in qpos_list:
            if len(qpos) != 7:
                raise ValueError(f"expected 7 free-joint qpos values, got {len(qpos)}")
            mujoco.mj_resetData(model, data)
            for i in range(7):
                root_qpos[i] = float(qpos[i])
            mujoco.mj_forward(model, data)
            renderer.update_scene(data, camera=cam)
            frames.append(renderer.render().copy())
    return frames


def render_trajectory_to_mp4(
    samples: Sequence[dict[str, Any]],
    frame_times_ns: Sequence[int],
    out_mp4: str | Path,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    crf: int = 18,
    preset: str = "medium",
    camera_preset: str = "wide",
    ffmpeg_bin: str | None = None,
    xml_path: str | Path = DEFAULT_QUAD_XML,
) -> None:
    """Render one RGB24 frame per `frame_times_ns` entry and pipe into ffmpeg `libx264`."""
    if np is None:
        raise RuntimeError("numpy is required for render_trajectory_to_mp4")
    if not samples:
        raise ValueError("samples must not be empty")
    if not frame_times_ns:
        raise ValueError("frame_times_ns must not be empty")

    encoder = ffmpeg_bin or require_ffmpeg()
    out_path = Path(out_mp4)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    model = prepare_offscreen_model(xml_path, width=width, height=height)
    data = mujoco.MjData(model)
    cam = make_fixed_free_camera(camera_preset)
    sample_times_ns = [int(s["t_mono_ns"]) for s in samples]

    cmd = [
        encoder,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{int(width)}x{int(height)}",
        "-r",
        str(int(fps)),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        str(int(crf)),
        "-preset",
        preset,
        "-movflags",
        "+faststart",
        str(out_path),
    ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    write_exc: BaseException | None = None
    try:
        assert proc.stdin is not None
        with mujoco.Renderer(model, height=int(height), width=int(width)) as renderer:
            root_qpos = data.joint("root").qpos
            cached_idx: int | None = None
            cached_bytes: bytes | None = None

            for t_ns in frame_times_ns:
                idx = find_nearest_sample_index(sample_times_ns, int(t_ns))
                if idx != cached_idx or cached_bytes is None:
                    qpos = samples[idx]["qpos"]
                    for i in range(7):
                        root_qpos[i] = float(qpos[i])
                    mujoco.mj_forward(model, data)
                    renderer.update_scene(data, camera=cam)
                    rgb = renderer.render()
                    cached_bytes = np.ascontiguousarray(rgb, dtype=np.uint8).tobytes()
                    cached_idx = idx
                proc.stdin.write(cached_bytes)
    except BaseException as exc:
        write_exc = exc
    finally:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        rc = proc.wait()
        err_thread.join(timeout=2.0)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed (rc={rc}) while encoding {out_path}:\n{stderr_text}")
    if write_exc is not None:
        raise write_exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render a recorded TETHER quadrotor trajectory JSONL to MP4."
    )
    parser.add_argument("--traj", required=True, help="input trajectory JSONL from sim_bridge")
    parser.add_argument("--out", required=True, help="output MP4 file path")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument(
        "--camera-preset",
        choices=sorted(CAMERA_PRESETS),
        default="wide",
        help="camera framing preset (default: wide)",
    )
    parser.add_argument("--t-start-ns", type=int, default=None)
    parser.add_argument("--t-end-ns", type=int, default=None)
    args = parser.parse_args(argv)

    try:
        ffmpeg_bin = require_ffmpeg()
    except RuntimeError as exc:
        print(f"render_drone: {exc}", file=sys.stderr)
        return 2

    samples = load_trajectory(args.traj)
    t0 = int(samples[0]["t_mono_ns"]) if args.t_start_ns is None else int(args.t_start_ns)
    t1 = int(samples[-1]["t_mono_ns"]) if args.t_end_ns is None else int(args.t_end_ns)
    if t1 < t0:
        print("render_drone: t_end_ns must be >= t_start_ns", file=sys.stderr)
        return 2

    frame_times_ns: list[int] = []
    k = 0
    while True:
        t_k = t0 + int(round(k * 1_000_000_000 / args.fps))
        if t_k > t1:
            break
        frame_times_ns.append(t_k)
        k += 1

    render_trajectory_to_mp4(
        samples,
        frame_times_ns,
        args.out,
        width=args.width,
        height=args.height,
        fps=args.fps,
        camera_preset=args.camera_preset,
        ffmpeg_bin=ffmpeg_bin,
    )
    print(str(Path(args.out).resolve()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
