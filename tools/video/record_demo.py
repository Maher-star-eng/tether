#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Synchronized 3-video demo recorder for TETHER (drone.mp4, dashboard.mp4, combined.mp4).

Records a realtime stall-and-recover run without touching the host desktop screen:
  - Drone clip: offscreen MuJoCo render (`mujoco.Renderer`) from `sim_bridge --record-traj`.
  - Dashboard clips: two headless Chrome/Edge CDP captures (`1920x1080` and `1280x1080`)
    using fresh temporary profiles.
  - Shared wall-clock timeline: `time.perf_counter_ns()` across all processes so every
    output video has the exact same start instant, end instant, FPS, and frame count.
"""
from __future__ import annotations

import argparse
import bisect
from collections.abc import Sequence
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.request

_HERE = Path(__file__).resolve().parent
REPO_ROOT: Path = _HERE.parents[1]
SIM_BRIDGE_SCRIPT: Path = REPO_ROOT / "host" / "sim" / "sim_bridge.py"
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cdp  # noqa: E402
import render_drone  # noqa: E402
import replay_run  # noqa: E402

REPLAY_SCRIPT: Path = _HERE / "replay_run.py"


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _wait_http_200(
    url: str,
    sim_proc: subprocess.Popen[Any],
    timeout_s: float = 15.0,
) -> None:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if sim_proc.poll() is not None:
            raise RuntimeError(
                f"sim_bridge exited early (rc={sim_proc.returncode}) before dashboard answered HTTP 200"
            )
        try:
            with urllib.request.urlopen(url, timeout=0.4) as resp:
                if resp.status == 200:
                    resp.read()
                    return
        except Exception:
            pass
        time.sleep(0.03)
    raise TimeoutError(f"Dashboard at {url} did not return HTTP 200 within {timeout_s}s")


def compute_shared_timeline(
    stamps_a_ns: Sequence[int],
    stamps_b_ns: Sequence[int],
    fps: int,
) -> tuple[int, int, list[int]]:
    """Compute `(t_start_ns, t_end_ns, frame_times_ns)` across two capture timestamp lists.

    `t_start_ns` is the later of the two captures' first frames; `t_end_ns` is the
    earlier of their last frames; frame `k` sits at `t_start_ns + round(k * 1e9 / fps)`.
    """
    if fps <= 0:
        raise ValueError(f"fps must be > 0, got {fps}")
    if not stamps_a_ns or not stamps_b_ns:
        raise ValueError("both captures must have at least 1 frame")

    t_start_ns = max(int(stamps_a_ns[0]), int(stamps_b_ns[0]))
    t_end_ns = min(int(stamps_a_ns[-1]), int(stamps_b_ns[-1]))
    if t_end_ns < t_start_ns:
        raise ValueError(
            f"non-overlapping captures: t_start_ns={t_start_ns} > t_end_ns={t_end_ns}"
        )

    frame_times_ns: list[int] = []
    k = 0
    while True:
        t_k = t_start_ns + int(round(k * 1_000_000_000 / fps))
        if t_k > t_end_ns:
            break
        frame_times_ns.append(t_k)
        k += 1

    return t_start_ns, t_end_ns, frame_times_ns


def map_capture_frames(
    capture_stamps_ns: Sequence[int],
    frame_times_ns: Sequence[int],
) -> dict[str, Any]:
    """Map each output `t` in `frame_times_ns` to the latest captured frame `<= t`."""
    if not capture_stamps_ns:
        raise ValueError("capture_stamps_ns must not be empty")
    if not frame_times_ns:
        raise ValueError("frame_times_ns must not be empty")

    indices: list[int] = []
    for t_ns in frame_times_ns:
        idx = bisect.bisect_right(capture_stamps_ns, int(t_ns)) - 1
        if idx < 0:
            raise ValueError(
                f"output frame time {t_ns} precedes first captured frame {capture_stamps_ns[0]}"
            )
        indices.append(idx)

    unique_used = len(set(indices))
    received = len(capture_stamps_ns)
    out_n = len(frame_times_ns)
    duplicates = out_n - unique_used
    drops = received - unique_used

    return {
        "indices": indices,
        "frames_received": received,
        "output_frames": out_n,
        "unique_frames_used": unique_used,
        "duplicate_output_frames": duplicates,
        "dropped_frames": drops,
    }


def _pipe_jpegs_to_ffmpeg(
    cmd: list[str],
    jpeg_paths: Sequence[Path],
    label: str,
) -> None:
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
        last_path: Path | None = None
        last_bytes: bytes = b""
        for jp in jpeg_paths:
            if jp != last_path:
                last_bytes = jp.read_bytes()
                last_path = jp
            proc.stdin.write(last_bytes)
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
        raise RuntimeError(f"ffmpeg failed (rc={rc}) while encoding {label}:\n{stderr_text}")
    if write_exc is not None:
        raise write_exc


def encode_dashboard_mp4(
    jpeg_paths: Sequence[Path],
    out_mp4: Path,
    *,
    width: int,
    height: int,
    fps: int,
    ffmpeg_bin: str,
) -> None:
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-c:v",
        "mjpeg",
        "-framerate",
        str(int(fps)),
        "-i",
        "-",
        "-vf",
        f"scale={int(width)}:{int(height)}:flags=lanczos,setsar=1",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "18",
        "-preset",
        "medium",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    _pipe_jpegs_to_ffmpeg(cmd, jpeg_paths, str(out_mp4))


def encode_combined_mp4(
    traj_samples: Sequence[dict[str, Any]],
    dash1280_jpegs: Sequence[Path],
    frame_times_ns: Sequence[int],
    out_mp4: Path,
    *,
    fps: int,
    ffmpeg_bin: str,
    work_dir: Path,
) -> None:
    """Render drone directly at 640x1080 and hstack with 1280x1080 dash1280 -> 1920x1080."""
    temp_left = work_dir / "_drone_640x1080_tmp.mp4"
    try:
        render_drone.render_trajectory_to_mp4(
            traj_samples,
            frame_times_ns,
            temp_left,
            width=640,
            height=1080,
            fps=fps,
            crf=14,
            preset="fast",
            camera_preset="combined",
            ffmpeg_bin=ffmpeg_bin,
        )
        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(temp_left),
            "-f",
            "image2pipe",
            "-c:v",
            "mjpeg",
            "-framerate",
            str(int(fps)),
            "-i",
            "-",
            "-filter_complex",
            "[0:v]setsar=1[left];[1:v]scale=1280:1080:flags=lanczos,setsar=1[right];"
            "[left][right]hstack=inputs=2,format=yuv420p[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "18",
            "-preset",
            "medium",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        _pipe_jpegs_to_ffmpeg(cmd, dash1280_jpegs, str(out_mp4))
    finally:
        try:
            temp_left.unlink(missing_ok=True)
        except OSError:
            pass


def _format_timecode(offset_s: float) -> str:
    sign = "-" if offset_s < 0 else ""
    val = abs(offset_s)
    mins = int(val // 60)
    secs = val - mins * 60
    return f"{sign}{mins}:{secs:04.1f}"


def _extract_mode_changes(
    events_path: Path,
    t_start_ns: int,
    t_end_ns: int,
    fps: int,
    frame_count: int,
) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    if not events_path.is_file():
        return changes
    with open(events_path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("src") == "esc" and ev.get("event") == "MODE":
                mono_ns = int(ev.get("t_mono_ns", t_start_ns))
                sim_ns = int(ev.get("sim_time_ns", 0))
                offset_s = (mono_ns - t_start_ns) / 1_000_000_000.0
                frame_idx = max(0, min(max(0, frame_count - 1), int(round(offset_s * fps))))
                changes.append(
                    {
                        "from": ev.get("from"),
                        "to": ev.get("to"),
                        "reason": ev.get("reason"),
                        "tier": ev.get("tier"),
                        "fault_id": ev.get("fault_id"),
                        "sim_time_ns": sim_ns,
                        "sim_time_s": round(sim_ns / 1e9, 3),
                        "t_mono_ns": mono_ns,
                        "video_offset_s": round(offset_s, 3),
                        "video_timecode": _format_timecode(offset_s),
                        "video_frame": frame_idx,
                        "in_video_window": bool(t_start_ns <= mono_ns <= t_end_ns),
                    }
                )
    return changes


def stamp_label(mp4: Path, text: str, ffmpeg_bin: str) -> None:
    """Write `text` along the bottom of the clip (the dashboard shows the same words itself)."""
    font = next((f for f in (Path("C:/Windows/Fonts/arial.ttf"),
                             Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")) if f.is_file()), None)
    if font is None:
        raise RuntimeError("no font found for the on-screen label")
    escaped_font = font.as_posix().replace(":", "\\:")
    escaped = text.replace("\\", "").replace(":", "\\:").replace("'", "")
    draw = (f"drawtext=fontfile='{escaped_font}':text='{escaped}':fontsize=34:fontcolor=white:"
            "box=1:boxcolor=black@0.6:boxborderw=12:x=(w-text_w)/2:y=h-text_h-30")
    tmp = mp4.with_name(f"_{mp4.stem}_labelled.mp4")
    subprocess.run([ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp4), "-vf", draw,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "medium",
                    "-movflags", "+faststart", str(tmp)], check=True)
    os.replace(tmp, mp4)


def record_demo(
    *,
    out_dir: Path,
    seconds: float = 30.0,
    stall_at: float = 8.0,
    stall_for: float = 7.0,
    fake_wdt_ms: float = 300.0,
    guest_delay: float = 4.0,
    fps: int = 30,
    port: int = 0,
    browser_path: str | None = None,
    keep_frames: bool = False,
    diagnostics_out: dict[str, Any] | None = None,
    replay_events: Path | None = None,
    replay_traj: Path | None = None,
) -> dict[str, Any]:
    """Run one synchronized stall-and-recover capture and write all 3 MP4s + manifest.json."""
    # Step 1: Discover ffmpeg and browser early before starting anything.
    ffmpeg_bin = render_drone.require_ffmpeg()
    browser_bin = cdp.require_browser(browser_path)
    ffmpeg_ver = render_drone.ffmpeg_version_line(ffmpeg_bin)

    if (replay_events is None) != (replay_traj is None):
        raise ValueError("replay_events and replay_traj go together")
    replaying = replay_events is not None

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    dash_port = _pick_free_port() if int(port) == 0 else int(port)
    dash_url_full = f"http://127.0.0.1:{dash_port}/"
    dash_url_compact = f"http://127.0.0.1:{dash_port}/?layout=compact"

    shm_path = out_dir / "shm.bin"
    events_path = out_dir / "events.jsonl"
    metrics_path = out_dir / "metrics.json"
    traj_path = out_dir / "traj.jsonl"
    frames_1920_dir = out_dir / "frames_dash1920"
    frames_1280_dir = out_dir / "frames_dash1280"

    drone_mp4 = out_dir / "drone.mp4"
    dashboard_mp4 = out_dir / "dashboard.mp4"
    combined_mp4 = out_dir / "combined.mp4"
    manifest_path = out_dir / "manifest.json"

    dash1920 = cdp.HeadlessScreencast(browser_bin, 1920, 1080, name="dash1920")
    dash1280 = cdp.HeadlessScreencast(browser_bin, 1280, 1080, name="dash1280")
    sim_proc: subprocess.Popen[Any] | None = None
    sim_stderr_chunks: list[bytes] = []
    spawned_pids: dict[str, int | None] = {
        "sim_bridge": None,
        "dash1920_browser": None,
        "dash1280_browser": None,
        "dashboard_port": dash_port,
        "dash1920_cdp_port": None,
        "dash1280_cdp_port": None,
    }

    try:
        # Pre-warm both headless browsers on about:blank in parallel so cold startup
        # never eats into sim_bridge's --guest-delay window.
        launch_errors: list[BaseException] = []

        def _launch_one(cap: cdp.HeadlessScreencast) -> None:
            try:
                cap.launch(startup_timeout_s=25.0)
            except BaseException as exc:
                launch_errors.append(exc)

        t_l1 = threading.Thread(target=_launch_one, args=(dash1920,), daemon=True)
        t_l2 = threading.Thread(target=_launch_one, args=(dash1280,), daemon=True)
        t_l1.start()
        t_l2.start()
        t_l1.join()
        t_l2.join()
        if launch_errors:
            raise launch_errors[0]

        spawned_pids["dash1920_browser"] = dash1920.proc.pid if dash1920.proc else None
        spawned_pids["dash1280_browser"] = dash1280.proc.pid if dash1280.proc else None
        spawned_pids["dash1920_cdp_port"] = dash1920.cdp_port
        spawned_pids["dash1280_cdp_port"] = dash1280.cdp_port

        # Step 2: Start sim_bridge as a subprocess (headless, realtime).
        guest_args = (
            f"--stall-at {stall_at} --stall-for {stall_for}" if stall_for > 0.0 else ""
        )
        sim_cmd = [
            sys.executable,
            str(SIM_BRIDGE_SCRIPT),
            "--shm",
            str(shm_path),
            "--fake-guest",
            "--fake-wdt-ms",
            str(fake_wdt_ms),
            # The recording shows the tier-3 watchdog path, so the ESC's own staleness
            # timeout (ESC-04, on by default) is turned off here.
            "--esc-stale-ms",
            "0",
            "--guest-delay",
            str(guest_delay),
            "--seconds",
            str(seconds),
            "--dashboard",
            str(dash_port),
            "--exit-when-done",
            "--pace",
            "realtime",
            "--log",
            str(events_path),
            "--json",
            str(metrics_path),
            "--record-traj",
            str(traj_path),
        ]
        if guest_args:
            sim_cmd.extend(["--guest-args", guest_args])
        if replaying:
            # A recorded QNX-in-QEMU run instead of the host emulation (replay_run.py).
            sim_cmd = [
                sys.executable, str(REPLAY_SCRIPT),
                "--events", str(Path(replay_events).resolve()), "--traj", str(Path(replay_traj).resolve()),
                "--shm", str(shm_path), "--dashboard", str(dash_port), "--log", str(events_path),
                "--record-traj", str(traj_path), "--json", str(metrics_path), "--lead-in", str(guest_delay),
            ]

        sim_proc = subprocess.Popen(
            sim_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        spawned_pids["sim_bridge"] = sim_proc.pid

        def _drain_sim_err() -> None:
            assert sim_proc is not None and sim_proc.stderr is not None
            while True:
                chunk = sim_proc.stderr.read(4096)
                if not chunk:
                    break
                sim_stderr_chunks.append(chunk)

        sim_err_thread = threading.Thread(target=_drain_sim_err, daemon=True)
        sim_err_thread.start()

        # Step 3: As soon as dashboard answers HTTP 200, start both captures in parallel threads.
        # dash1920 uses the default 1920x1080 layout; dash1280 uses /?layout=compact.
        _wait_http_200(dash_url_full, sim_proc, timeout_s=15.0)

        cap_errors: list[BaseException] = []

        def _start_cap(cap: cdp.HeadlessScreencast, target_url: str, fdir: Path) -> None:
            try:
                # JPEG quality 80 for dual-1080p screencast encoding throughput. start_capture
                # starts the screencast itself; a second Page.startScreencast is rejected by
                # Chrome ("Screencast is already active").
                cap.start_capture(target_url, fdir, quality=80)
            except BaseException as exc:
                cap_errors.append(exc)

        tc1 = threading.Thread(
            target=_start_cap, args=(dash1920, dash_url_full, frames_1920_dir), daemon=True
        )
        tc2 = threading.Thread(
            target=_start_cap, args=(dash1280, dash_url_compact, frames_1280_dir), daemon=True
        )
        tc1.start()
        tc2.start()
        tc1.join()
        tc2.join()
        if cap_errors:
            raise cap_errors[0]

        # Step 4: Wait for sim_bridge to finish, then stop both captures and close browsers.
        sim_rc = sim_proc.wait()
        sim_err_thread.join(timeout=2.0)
        if sim_rc != 0:
            err_str = b"".join(sim_stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"sim_bridge exited with code {sim_rc}:\n{err_str}")

        ts1 = threading.Thread(target=dash1920.stop_capture, daemon=True)
        ts2 = threading.Thread(target=dash1280.stop_capture, daemon=True)
        ts1.start()
        ts2.start()
        ts1.join()
        ts2.join()

        browser_version = dash1920.browser_version
        dash1920.close()
        dash1280.close()
    finally:
        if diagnostics_out is not None:
            diagnostics_out.update(spawned_pids)
        _terminate_proc(sim_proc)
        if sim_proc is not None and sim_proc.stderr is not None:
            try:
                sim_proc.stderr.close()
            except OSError:
                pass
        dash1920.close()
        dash1280.close()
        try:
            shm_path.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        # Step 5: Compute shared wall-clock timeline and map both captures.
        t_start_ns, t_end_ns, frame_times_ns = compute_shared_timeline(
            dash1920.frame_timestamps_ns,
            dash1280.frame_timestamps_ns,
            fps=fps,
        )
        map_1920 = map_capture_frames(dash1920.frame_timestamps_ns, frame_times_ns)
        map_1280 = map_capture_frames(dash1280.frame_timestamps_ns, frame_times_ns)

        jpegs_1920 = [dash1920.frame_paths[i] for i in map_1920["indices"]]
        jpegs_1280 = [dash1280.frame_paths[i] for i in map_1280["indices"]]
        traj_samples = render_drone.load_trajectory(traj_path)

        # Step 6: Encode drone.mp4, dashboard.mp4, and combined.mp4 (all exact frame_count @ fps).
        render_drone.render_trajectory_to_mp4(
            traj_samples,
            frame_times_ns,
            drone_mp4,
            width=1920,
            height=1080,
            fps=fps,
            camera_preset="wide",
            ffmpeg_bin=ffmpeg_bin,
        )
        if replaying:
            stamp_label(drone_mp4, replay_run.LABEL, ffmpeg_bin)
        encode_dashboard_mp4(
            jpegs_1920,
            dashboard_mp4,
            width=1920,
            height=1080,
            fps=fps,
            ffmpeg_bin=ffmpeg_bin,
        )
        encode_combined_mp4(
            traj_samples,
            jpegs_1280,
            frame_times_ns,
            combined_mp4,
            fps=fps,
            ffmpeg_bin=ffmpeg_bin,
            work_dir=out_dir,
        )

        # Step 7: Write manifest.json (strictly relative output paths; no host usernames or PIDs).
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        frame_count = len(frame_times_ns)
        wall_span_s = (t_end_ns - t_start_ns) / 1_000_000_000.0
        mode_changes = _extract_mode_changes(
            events_path,
            t_start_ns=t_start_ns,
            t_end_ns=t_end_ns,
            fps=fps,
            frame_count=frame_count,
        )

        unique_fps_1920 = (
            round(map_1920["unique_frames_used"] / wall_span_s, 2) if wall_span_s > 0.0 else 0.0
        )
        unique_fps_1280 = (
            round(map_1280["unique_frames_used"] / wall_span_s, 2) if wall_span_s > 0.0 else 0.0
        )

        manifest: dict[str, Any] = {
            "tool": "record_demo.py",
            "label": metrics.get(
                "label", "MuJoCo sim on host (fake-wdt host emulation; no QEMU)"
            ),
            "versions": {
                "mujoco": metrics.get("mujoco_version", "unknown"),
                "python": platform.python_version(),
                "ffmpeg": ffmpeg_ver,
                "browser": browser_version,
            },
            "scenario": {
                "source": "replay of a recorded QNX-in-QEMU run",
                "replayed_s": metrics.get("replayed_s"),
                "fps": fps,
            } if replaying else {
                "source": "host emulation (fake guest, no QEMU)",
                "seconds": seconds,
                "stall_at": stall_at,
                "stall_for": stall_for,
                "fake_wdt_ms": fake_wdt_ms,
                "guest_delay": guest_delay,
                "fps": fps,
            },
            "fps": fps,
            "frame_count": frame_count,
            "duration_s": round(frame_count / fps, 6),
            "t_start_mono_ns": t_start_ns,
            "t_end_mono_ns": t_end_ns,
            "wall_span_s": round(wall_span_s, 6),
            "captures": {
                "dash1920": {
                    "resolution": "1920x1080",
                    "layout": "default",
                    "frames_received": map_1920["frames_received"],
                    "unique_frames_used": map_1920["unique_frames_used"],
                    "unique_fps": unique_fps_1920,
                    "duplicate_output_frames": map_1920["duplicate_output_frames"],
                    "dropped_frames": map_1920["dropped_frames"],
                },
                "dash1280": {
                    "resolution": "1280x1080",
                    "layout": "compact",
                    "frames_received": map_1280["frames_received"],
                    "unique_frames_used": map_1280["unique_frames_used"],
                    "unique_fps": unique_fps_1280,
                    "duplicate_output_frames": map_1280["duplicate_output_frames"],
                    "dropped_frames": map_1280["dropped_frames"],
                },
            },
            "trajectory_samples": len(traj_samples),
            "mode_changes": mode_changes,
            "demo_steps": [
                {
                    "step": n,
                    "name": name,
                    "video_offset_s": round((rec["t_mono_ns"] - t_start_ns) / 1e9, 3),
                    "video_timecode": _format_timecode((rec["t_mono_ns"] - t_start_ns) / 1e9),
                }
                for n, name, rec in (replay_run.key_events(replay_run.read_jsonl(events_path)) if replaying else [])
            ],
            "outputs": {
                "drone_mp4": drone_mp4.relative_to(out_dir).as_posix(),
                "dashboard_mp4": dashboard_mp4.relative_to(out_dir).as_posix(),
                "combined_mp4": combined_mp4.relative_to(out_dir).as_posix(),
                "manifest_json": manifest_path.relative_to(out_dir).as_posix(),
            },
        }
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest
    finally:
        # Step 8: Delete temporary JPEG directories unless --keep-frames.
        if not keep_frames:
            shutil.rmtree(frames_1920_dir, ignore_errors=True)
            shutil.rmtree(frames_1280_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    default_stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    default_out = REPO_ROOT / "build" / "video" / default_stamp

    parser = argparse.ArgumentParser(
        description="Record synchronized offscreen drone + headless dashboard MP4 demo clips."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=default_out,
        help="output directory (default: build/video/<YYYYmmdd-HHMMSS>)",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--from-run", nargs=2, type=Path, metavar=("EVENTS", "TRAJ"),
        help="render a recorded QNX-in-QEMU run: the sim's event log and trajectory (results/raw/kh-*-{log,traj}.jsonl)",
    )
    source.add_argument(
        "--emulation", action="store_true",
        help="host emulation with a fake guest, no QEMU; for testing this tool, not for the submission video",
    )
    parser.add_argument("--seconds", type=float, default=30.0, help="flight scenario duration in s")
    parser.add_argument("--stall-at", type=float, default=8.0, help="guest stall start time in s")
    parser.add_argument("--stall-for", type=float, default=7.0, help="guest stall duration in s")
    parser.add_argument("--fake-wdt-ms", type=float, default=300.0, help="fake watchdog timeout in ms")
    parser.add_argument(
        "--guest-delay",
        type=float,
        default=4.0,
        help="seconds drone sits DISARMED on ground before guest spawns (default: 4.0)",
    )
    parser.add_argument("--fps", type=int, default=30, help="output video frame rate (default: 30)")
    parser.add_argument("--port", type=int, default=0, help="dashboard port (0 = pick free port)")
    parser.add_argument("--browser", default=None, help="explicit Chrome/Edge executable path")
    parser.add_argument(
        "--keep-frames",
        action="store_true",
        help="retain raw CDP screencast JPEG directories on disk",
    )
    args = parser.parse_args(argv)

    try:
        manifest = record_demo(
            out_dir=args.out,
            seconds=float(args.seconds),
            stall_at=float(args.stall_at),
            stall_for=float(args.stall_for),
            fake_wdt_ms=float(args.fake_wdt_ms),
            guest_delay=float(args.guest_delay),
            fps=int(args.fps),
            port=int(args.port),
            browser_path=args.browser,
            keep_frames=bool(args.keep_frames),
            replay_events=None if args.from_run is None else args.from_run[0],
            replay_traj=None if args.from_run is None else args.from_run[1],
        )
    except KeyboardInterrupt:
        print("record_demo: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"record_demo: {exc}", file=sys.stderr)
        return 1

    out_resolved = args.out.resolve()
    outs = manifest["outputs"]
    print(f"drone.mp4:     {out_resolved / outs['drone_mp4']}")
    print(f"dashboard.mp4: {out_resolved / outs['dashboard_mp4']}")
    print(f"combined.mp4:  {out_resolved / outs['combined_mp4']}")
    print(f"manifest.json: {out_resolved / outs['manifest_json']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
