#!/usr/bin/env python3
"""Render the TETHER hackathon demo video (1920x1080, 30 fps, H.264 + AAC).

Usage:
    python tools/video/make_submission_video.py              # full 1080p render
    python tools/video/make_submission_video.py --preview    # fast 960x540 render
    python tools/video/make_submission_video.py --only 5     # render only scene 5 (+ audio check)
    python tools/video/make_submission_video.py --skip-existing

Dependencies: Python 3.12 stdlib, Pillow, numpy, imageio_ffmpeg.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterator

import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFont


# ---------------------------------------------------------------------------
# Paths, video settings, and palette
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIO_PATH = REPO_ROOT / "build" / "video" / "edit" / "voice_fast.mp3"
DEFAULT_OUTPUT = REPO_ROOT / "build" / "video" / "edit" / "tether-demo.mp4"
PREVIEW_OUTPUT = REPO_ROOT / "build" / "video" / "edit" / "tether-demo-preview.mp4"
TMP_ROOT = REPO_ROOT / "build" / "video" / "edit" / "tmp"

FPS = 30
VIDEO_TIMESCALE = 15360
SCENE_FADE_SEC = 0.20  # 0.2 s out + 0.2 s in = 0.4 s fade-through-black

PERSISTENT_TAG_TEXT = (
    "QNX 8.0 in QEMU/KVM nested in WSL2 · replay of recorded runs"
)

# Dark dashboard-matched palette (RGB tuples)
BG_RGB = (11, 15, 20)          # #0b0f14
PANEL_RGB = (16, 23, 34)       # #101722
PANEL_ALT_RGB = (13, 19, 28)   # #0d131c
BORDER_RGB = (35, 50, 70)      # #233246
GRID_RGB = (24, 34, 48)        # #182230
CYAN_RGB = (56, 189, 248)      # #38bdf8
GREEN_RGB = (52, 211, 153)     # #34d399
AMBER_RGB = (245, 158, 11)     # #f59e0b
RED_RGB = (239, 68, 68)        # #ef4444
WHITE_RGB = (248, 250, 252)    # #f8fafc
MUTED_RGB = (148, 163, 184)    # #94a3b8
DIM_RGB = (100, 116, 139)      # #64748b

FONT_CANDIDATES = {
    "regular": [
        Path("C:/Windows/Fonts/segoeui.ttf"),
        Path("C:/Windows/Fonts/arial.ttf"),
    ],
    "bold": [
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf"),
    ],
    "mono": [
        Path("C:/Windows/Fonts/consola.ttf"),
        Path("C:/Windows/Fonts/lucon.ttf"),
    ],
    "mono_bold": [
        Path("C:/Windows/Fonts/consolab.ttf"),
        Path("C:/Windows/Fonts/consola.ttf"),
    ],
}


# ---------------------------------------------------------------------------
# Editable timeline (seconds on voice_fast.mp3; each scene ends at next start)
# ---------------------------------------------------------------------------

SCENES: list[dict] = [
    {
        "id": 1,
        "start": 0.0,
        "end": 8.2,
        "kind": "hero_title",
        "label": "Hero title",
        "show_tag": False,
        "image": "build/video/qnx/thumbnail-hero.jpg",
        "title": "TETHER",
        "subtitle": "the robot survives its own crash",
    },
    {
        "id": 2,
        "start": 8.2,
        "end": 17.1,
        "kind": "clip_caption",
        "label": "System overview clip",
        "show_tag": True,
        "video": "build/video/qnx/combined.mp4",
        "clip_start": 3.0,
        "caption": (
            "2 new QNX 8.0 PCI drivers · 500 Hz flight controller · "
            "shared memory · 1 kg quadrotor"
        ),
    },
    {
        "id": 3,
        "start": 17.1,
        "end": 29.0,
        "kind": "tier1_crash",
        "label": "TIER 1 · crash",
        "show_tag": True,
        "video": "build/video/qnx/combined.mp4",
        "clip_start": 15.0,
        "caption": "TIER 1 · crash",
    },
    {
        "id": 4,
        "start": 29.0,
        "end": 37.6,
        "kind": "tier2_hang",
        "label": "TIER 2 · hang",
        "show_tag": True,
        "video": "build/video/qnx/combined.mp4",
        "clip_start": 27.5,
        "caption": "TIER 2 · hang",
    },
    {
        "id": 5,
        "start": 37.6,
        "end": 49.0,
        "kind": "tier3_stall",
        "label": "TIER 3 · whole-guest stall",
        "show_tag": True,
        "video": "build/video/qnx/combined.mp4",
        "clip_start": 39.0,
        "caption": "TIER 3 · whole-guest stall",
        "bite_offset_s": 3.0,
    },
    {
        "id": 6,
        "start": 49.0,
        "end": 60.3,
        "kind": "reboot_banner",
        "label": "VM reset and banner",
        "show_tag": True,
        "video": "build/video/qnx/combined.mp4",
        "clip_start": 61.0,
        "banner_image": "codelab/qnx-watchdog-never-fires/06b-dashboard-watchdog-banner.png",
        "banner_tail_s": 3.0,
        "caption": (
            "VM resets · drone lands · LAST RESET: WATCHDOG (0x1200) · "
            "climbs back to 1 m"
        ),
    },
    {
        "id": 7,
        "start": 60.3,
        "end": 82.7,
        "kind": "codelab_section",
        "label": "The watchdog that never fired",
        "show_tag": True,
        "title": "The watchdog that never fired",
        "img_mismatch": "codelab/qnx-watchdog-never-fires/04-width-mismatch.png",
        "img_diff": "codelab/qnx-watchdog-never-fires/05-ecam-trace-diff.png",
        "gif_compare": "codelab/qnx-watchdog-never-fires/01-wrong-vs-right.gif",
        "captions": [
            "QEMU i6300esb needs exact 16-bit / 8-bit config writes",
            "in our setup they arrived as 4-byte writes",
            "fix: map the ECAM config page → became our QNX codelab",
        ],
    },
    {
        "id": 8,
        "start": 82.7,
        "end": 98.8,
        "kind": "gif_pair",
        "label": "Wrong-way crash vs right-way recovery",
        "show_tag": True,
        "gif_first": "codelab/qnx-watchdog-never-fires/03-wrong-way-crash.gif",
        "gif_second": "codelab/qnx-watchdog-never-fires/06-right-way-recovery.gif",
        "caption_first": "a 2 N push flips a frozen quadrotor within 1 s",
        "caption_second": "300 ms monitors start the descent ~700 ms before the bite",
    },
    {
        "id": 9,
        "start": 98.8,
        "end": 109.8,
        "kind": "least_privilege",
        "label": "Least-privilege architecture",
        "show_tag": True,
        "image": "codelab/qnx-watchdog-never-fires/07-least-privilege-layers.png",
        "chips": [
            "resource managers",
            "SCHED_SPORADIC (32 replenishments)",
            "HAM",
            "pulses",
            "slog2",
            "procmgr_ability: unprivileged controller",
        ],
    },
    {
        "id": 10,
        "start": 109.8,
        "end": 134.8,
        "kind": "blackbox",
        "label": "BlackBox autopsy and traceprinter",
        "show_tag": True,
        "img_first": "build/video/qnx/shot-blackbox-autopsy.png",
        "img_second": "build/video/qnx/shot-traceprinter-judge.png",
        "first_dur_s": 12.0,
        "captions": [
            "guest RAM vanishes on reset, BAR2 shared memory survives",
            "0 reader threads · Ring-0 events into dual 1 MiB BAR2 banks",
            "decoded in < 3 ms while QNX reboots · traceprinter-clean .kev",
            "host CPU steal vs guest delay: scan < 50 µs",
        ],
    },
    {
        "id": 11,
        "start": 134.8,
        "end": 150.3,
        "kind": "evidence_card",
        "label": "Evidence counters",
        "show_tag": False,
        "counters": [
            (1000, "1000", "faults recovered", CYAN_RGB),
            (6, "6", "BlackBox scenarios", GREEN_RGB),
            (5, "5", "LinkGuard runs", CYAN_RGB),
            (20, "20", "driver runs", GREEN_RGB),
        ],
        "mono_line": "./tether judge  — no QNX licence needed",
    },
    {
        "id": 12,
        "start": 150.3,
        "end": 167.9,
        "kind": "sofie_card",
        "label": "ROOT SOFIE network inside QNX",
        "show_tag": False,
        "title": "ROOT SOFIE network inside QNX",
        "lines": [
            "0.4 µs per window",
            "warns ~3 s before a gradual-stall bite",
            "but: more false alarms than a simple CPU threshold · can't foresee instant freezes",
        ],
        "final_line": "AI warns. Hardware decides.",
    },
    {
        "id": 13,
        "start": 167.9,
        "end": 177.9,
        "kind": "end_card",
        "label": "End card",
        "show_tag": False,
        "repo": "github.com/Maher-star-eng/tether",
        "commands": [
            "./tether judge   (Linux / WSL2)",
            "./tether demo   (full QNX guest)",
        ],
        "lab": "Watchdog Lab: maher-star-eng.github.io/tether/lab/",
    },
]


# ---------------------------------------------------------------------------
# Render configuration & font cache
# ---------------------------------------------------------------------------

@dataclass
class RenderConfig:
    ffmpeg: str
    width: int
    height: int
    fps: int
    preview: bool
    tmp_dir: Path
    skip_existing: bool

    @property
    def scale(self) -> float:
        return self.width / 1920.0

    def s(self, px: float) -> int:
        return max(1, round(px * self.scale))

    def sf(self, px: float) -> float:
        return px * self.scale


class FontBook:
    """Lazy-cached Windows font loader with safe fallback to Pillow default."""

    def __init__(self) -> None:
        self._resolved: dict[str, Path | None] = {}
        for role, candidates in FONT_CANDIDATES.items():
            found = next((p for p in candidates if p.is_file()), None)
            self._resolved[role] = found
        self._cache: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

    def get(self, role: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        size = max(8, int(round(size)))
        key = (role, size)
        if key in self._cache:
            return self._cache[key]
        path = self._resolved.get(role)
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont
        if path is not None:
            try:
                font = ImageFont.truetype(str(path), size=size)
            except OSError:
                font = self._default_font(size)
        else:
            font = self._default_font(size)
        self._cache[key] = font
        return font

    @staticmethod
    def _default_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()


FONTS = FontBook()


# ---------------------------------------------------------------------------
# Math, timing, and easing helpers
# ---------------------------------------------------------------------------

def clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else (1.0 if x >= 1.0 else x)


def smoothstep(u: float) -> float:
    u = clamp01(u)
    return u * u * (3.0 - 2.0 * u)


def ease_out_cubic(u: float) -> float:
    u = clamp01(u)
    return 1.0 - (1.0 - u) ** 3


def fade_envelope(
    t: float,
    t_in_start: float,
    fade_in: float = 0.4,
    t_out_start: float | None = None,
    fade_out: float = 0.35,
) -> float:
    if t < t_in_start:
        return 0.0
    a = 1.0 if fade_in <= 0 else smoothstep((t - t_in_start) / fade_in)
    if t_out_start is not None and t > t_out_start:
        out_a = 0.0 if fade_out <= 0 else 1.0 - smoothstep((t - t_out_start) / fade_out)
        a *= out_a
    return clamp01(a)


def scene_frame_span(scene: dict, fps: int = FPS) -> tuple[int, int, int, float]:
    """Return (start_frame, end_frame, num_frames, exact_duration_s).

    Using cumulative frame boundaries prevents any rounding drift across scenes.
    """
    start_f = round(scene["start"] * fps)
    end_f = round(scene["end"] * fps)
    num_f = max(1, end_f - start_f)
    return start_f, end_f, num_f, num_f / fps


# ---------------------------------------------------------------------------
# FFmpeg execution helpers
# ---------------------------------------------------------------------------

def encode_video_args(cfg: RenderConfig) -> list[str]:
    return [
        "-c:v", "libx264",
        "-preset", "veryfast" if cfg.preview else "medium",
        "-crf", "23" if cfg.preview else "18",
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
        "-level:v", "4.1",
        "-r", str(cfg.fps),
        "-video_track_timescale", str(VIDEO_TIMESCALE),
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-an",
    ]


def run_ffmpeg(cmd: list[str], desc: str) -> None:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"\n[ERROR] ffmpeg failed during: {desc}", file=sys.stderr)
        print(f"Command: {' '.join(cmd)}", file=sys.stderr)
        if proc.stderr:
            print("ffmpeg stderr:\n" + proc.stderr.strip(), file=sys.stderr)
        raise RuntimeError(f"ffmpeg exited with code {proc.returncode} ({desc})")


def pipe_rgb_frames_to_mp4(
    cfg: RenderConfig,
    out_path: Path,
    num_frames: int,
    frame_iter: Iterator[Image.Image],
    desc: str,
    fade_in: float = SCENE_FADE_SEC,
    fade_out: float = SCENE_FADE_SEC,
) -> None:
    """Stream exact num_frames RGB Pillow images into ffmpeg to produce a segment."""
    dur = num_frames / cfg.fps
    vf_parts: list[str] = []
    if fade_in > 0:
        vf_parts.append(f"fade=t=in:st=0:d={fade_in:.4f}")
    if fade_out > 0:
        st_out = max(0.0, dur - fade_out)
        vf_parts.append(f"fade=t=out:st={st_out:.4f}:d={fade_out:.4f}")
    vf_parts.append("format=yuv420p")

    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-f", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{cfg.width}x{cfg.height}",
        "-r", str(cfg.fps),
        "-i", "pipe:0",
        "-vf", ",".join(vf_parts),
        "-frames:v", str(num_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    _pipe_images_to_ffmpeg(cmd, frame_iter, expected_mode="RGB", expected_size=(cfg.width, cfg.height), desc=desc)


def pipe_clip_with_rgba_hud(
    cfg: RenderConfig,
    clip_path: Path,
    clip_start: float,
    out_path: Path,
    num_frames: int,
    hud_height: int,
    hud_iter: Iterator[Image.Image],
    desc: str,
    fade_in: float = SCENE_FADE_SEC,
    fade_out: float = SCENE_FADE_SEC,
) -> None:
    """Trim a video clip and overlay a bottom RGBA HUD stream of exact duration."""
    dur = num_frames / cfg.fps
    st_out = max(0.0, dur - fade_out)
    y_pos = cfg.height - hud_height

    filter_complex = (
        f"[0:v]tpad=stop_mode=clone:stop_duration=20,"
        f"fps={cfg.fps},"
        f"scale={cfg.width}:{cfg.height}:flags=lanczos,"
        f"setsar=1,"
        f"trim=duration={dur:.4f},setpts=PTS-STARTPTS[base];"
        f"[base][1:v]overlay=0:{y_pos}:shortest=1,"
        f"fade=t=in:st=0:d={fade_in:.4f},"
        f"fade=t=out:st={st_out:.4f}:d={fade_out:.4f},"
        f"format=yuv420p[vout]"
    )

    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{clip_start:.4f}",
        "-i", str(clip_path),
        "-f", "rawvideo",
        "-pix_fmt", "rgba",
        "-s", f"{cfg.width}x{hud_height}",
        "-r", str(cfg.fps),
        "-i", "pipe:0",
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-frames:v", str(num_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    _pipe_images_to_ffmpeg(
        cmd,
        hud_iter,
        expected_mode="RGBA",
        expected_size=(cfg.width, hud_height),
        desc=desc,
    )


def _pipe_images_to_ffmpeg(
    cmd: list[str],
    frame_iter: Iterator[Image.Image],
    expected_mode: str,
    expected_size: tuple[int, int],
    desc: str,
) -> None:
    with tempfile.TemporaryFile(mode="w+b") as err_file:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
        )
        assert proc.stdin is not None
        broken_pipe = False
        try:
            for img in frame_iter:
                if img.mode != expected_mode:
                    img = img.convert(expected_mode)
                if img.size != expected_size:
                    raise ValueError(
                        f"{desc}: expected frame {expected_size}, got {img.size}"
                    )
                proc.stdin.write(img.tobytes())
        except BrokenPipeError:
            broken_pipe = True
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

        rc = proc.wait()
        if rc != 0 or broken_pipe:
            err_file.seek(0)
            stderr_text = err_file.read().decode("utf-8", errors="replace").strip()
            print(f"\n[ERROR] ffmpeg pipe failed during: {desc}", file=sys.stderr)
            print(f"Command: {' '.join(cmd)}", file=sys.stderr)
            if stderr_text:
                print("ffmpeg stderr:\n" + stderr_text, file=sys.stderr)
            raise RuntimeError(f"ffmpeg exited with code {rc} ({desc})")


def xfade_two_segments(
    cfg: RenderConfig,
    seg_a: Path,
    seg_b: Path,
    out_path: Path,
    offset_s: float,
    xfade_dur_s: float,
    total_frames: int,
    desc: str,
    fade_in: float = SCENE_FADE_SEC,
    fade_out: float = SCENE_FADE_SEC,
) -> None:
    """Smoothly crossfade two identically encoded segments with exact frame count."""
    dur = total_frames / cfg.fps
    tail_parts: list[str] = []
    if fade_in > 0:
        tail_parts.append(f"fade=t=in:st=0:d={fade_in:.4f}")
    if fade_out > 0:
        st_out = max(0.0, dur - fade_out)
        tail_parts.append(f"fade=t=out:st={st_out:.4f}:d={fade_out:.4f}")
    tail_parts.append("format=yuv420p")
    tail_vf = ",".join(tail_parts)

    filter_complex = (
        f"[0:v]fps={cfg.fps},settb=1/{VIDEO_TIMESCALE}[a];"
        f"[1:v]fps={cfg.fps},settb=1/{VIDEO_TIMESCALE}[b];"
        f"[a][b]xfade=transition=fade:duration={xfade_dur_s:.6f}:offset={offset_s:.6f},"
        f"{tail_vf}[vout]"
    )
    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(seg_a),
        "-i", str(seg_b),
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-frames:v", str(total_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    run_ffmpeg(cmd, desc)


# ---------------------------------------------------------------------------
# Pillow drawing, layout, and Ken-Burns helpers
# ---------------------------------------------------------------------------

def text_size(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def draw_text_centered_y(
    draw: ImageDraw.ImageDraw,
    x: int,
    cy: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, ...],
) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    y = int(round(cy - h / 2 - bbox[1]))
    draw.text((x - bbox[0], y), text, font=font, fill=fill)
    return w, h


def draw_text_centered(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, ...],
) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    x = int(round(cx - w / 2 - bbox[0]))
    y = int(round(cy - h / 2 - bbox[1]))
    draw.text((x, y), text, font=font, fill=fill)
    return w, h


def wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    for word in words:
        trial = word if not cur else f"{cur} {word}"
        w, _ = text_size(draw, trial, font)
        if w <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def composite_rgba(
    base_rgb: Image.Image,
    overlay_rgba: Image.Image,
    opacity: float = 1.0,
) -> None:
    if opacity <= 0.001:
        return
    if opacity >= 0.999:
        base_rgb.paste(overlay_rgba, (0, 0), overlay_rgba)
        return
    alpha_band = overlay_rgba.getchannel("A")
    scaled_alpha = alpha_band.point(lambda p: int(p * opacity))
    base_rgb.paste(overlay_rgba, (0, 0), scaled_alpha)


def make_dark_grid_bg(
    cfg: RenderConfig,
    glow_center: tuple[float, float] = (0.5, 0.35),
    glow_rgb: tuple[int, int, int] = CYAN_RGB,
    glow_strength: float = 0.075,
) -> Image.Image:
    """Create a calm dark dashboard-style background with subtle grid & radial glow."""
    w, h = cfg.width, cfg.height
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    gx, gy = glow_center
    dist2 = ((xs - gx) * (w / h)) ** 2 + (ys - gy) ** 2
    glow = np.exp(-dist2 * 2.2) * glow_strength

    # Subtle edge vignette
    vdist2 = (xs - 0.5) ** 2 + (ys - 0.5) ** 2
    vig = np.clip(1.0 - vdist2 * 0.45, 0.72, 1.0)

    arr = np.empty((h, w, 3), dtype=np.float32)
    for c in range(3):
        arr[:, :, c] = BG_RGB[c] * vig + glow_rgb[c] * glow

    # Faint dark technical grid
    step = cfg.s(64)
    grid_mask = np.zeros((h, w), dtype=bool)
    grid_mask[::step, :] = True
    grid_mask[:, ::step] = True
    for c in range(3):
        arr[:, :, c] = np.where(
            grid_mask,
            arr[:, :, c] * 0.65 + GRID_RGB[c] * 0.35,
            arr[:, :, c],
        )

    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")


def fit_image_on_dark_canvas(
    img_path: Path,
    canvas_w: int,
    canvas_h: int,
    mode: str = "contain",
    margins: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> Image.Image:
    """Load an image and fit/cover it cleanly onto a dark #0b0f14 RGB canvas.

    margins = (left, top, right, bottom).
    """
    src = Image.open(img_path).convert("RGB")
    sw, sh = src.size
    ml, mt, mr, mb = margins
    box_w = max(1, canvas_w - ml - mr)
    box_h = max(1, canvas_h - mt - mb)

    if mode == "cover":
        scale = max(box_w / sw, box_h / sh)
    else:
        scale = min(box_w / sw, box_h / sh)

    nw = max(1, int(round(sw * scale)))
    nh = max(1, int(round(sh * scale)))
    resized = src.resize((nw, nh), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (canvas_w, canvas_h), BG_RGB)
    ox = ml + (box_w - nw) // 2
    oy = mt + (box_h - nh) // 2

    if mode == "cover":
        crop_x = max(0, (nw - box_w) // 2)
        crop_y = max(0, (nh - box_h) // 2)
        cropped = resized.crop((crop_x, crop_y, crop_x + box_w, crop_y + box_h))
        canvas.paste(cropped, (ml, mt))
    else:
        canvas.paste(resized, (ox, oy))
    return canvas


def ken_burns_frame(
    base_canvas: Image.Image,
    out_size: tuple[int, int],
    progress: float,
    zoom_start: float = 1.00,
    zoom_end: float = 1.06,
    pan_target: tuple[float, float] = (0.5, 0.5),
    preview: bool = False,
) -> Image.Image:
    """Sub-pixel smooth Ken-Burns zoom/pan with zero integer-pixel jitter."""
    out_w, out_h = out_size
    src_w, src_h = base_canvas.size
    u = clamp01(progress)
    z = zoom_start + (zoom_end - zoom_start) * u
    z = max(1.0, z)

    crop_w = src_w / z
    crop_h = src_h / z
    slack_x = max(0.0, src_w - crop_w)
    slack_y = max(0.0, src_h - crop_h)

    px = 0.5 + (pan_target[0] - 0.5) * u
    py = 0.5 + (pan_target[1] - 0.5) * u
    x0 = px * slack_x
    y0 = py * slack_y

    a = crop_w / out_w
    e = crop_h / out_h
    resample = Image.Resampling.BILINEAR if preview else Image.Resampling.BICUBIC
    return base_canvas.transform(
        (out_w, out_h),
        Image.Transform.AFFINE,
        (a, 0.0, x0, 0.0, e, y0),
        resample=resample,
    )


# ---------------------------------------------------------------------------
# Reusable HUD overlays (persistent tag, lower-third captions, badges)
# ---------------------------------------------------------------------------

def draw_persistent_tag_on(
    img: Image.Image,
    cfg: RenderConfig,
    y_offset: int = 0,
) -> None:
    """Draw the small bottom-right persistent tag onto an RGBA image."""
    draw = ImageDraw.Draw(img, "RGBA")
    font = FONTS.get("regular", cfg.s(15))
    tw, th = text_size(draw, PERSISTENT_TAG_TEXT, font)

    pad_x = cfg.s(14)
    pad_y = cfg.s(8)
    dot_r = cfg.s(3.5)
    dot_gap = cfg.s(10)

    pill_w = pad_x * 2 + int(dot_r * 2) + dot_gap + tw
    pill_h = th + pad_y * 2

    x2 = img.width - cfg.s(26)
    y2 = img.height - cfg.s(18) - y_offset
    x1 = x2 - pill_w
    y1 = y2 - pill_h

    draw.rounded_rectangle(
        [x1, y1, x2, y2],
        radius=cfg.s(8),
        fill=(*BG_RGB, 224),
        outline=(*BORDER_RGB, 220),
        width=max(1, cfg.s(1)),
    )
    dot_cx = x1 + pad_x + dot_r
    dot_cy = (y1 + y2) / 2
    draw.ellipse(
        [dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r],
        fill=(*GREEN_RGB, 235),
    )
    draw_text_centered_y(
        draw,
        int(dot_cx + dot_r + dot_gap),
        int(dot_cy),
        PERSISTENT_TAG_TEXT,
        font,
        (*MUTED_RGB, 240),
    )


def build_persistent_tag_overlay(cfg: RenderConfig) -> Image.Image:
    img = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
    draw_persistent_tag_on(img, cfg)
    return img


def build_lower_third_overlay(
    cfg: RenderConfig,
    text: str,
    accent: tuple[int, int, int] = CYAN_RGB,
    subtext: str | None = None,
    max_width_1080: int = 1280,
    bottom_margin_1080: int = 34,
) -> Image.Image:
    """Create a full-frame RGBA overlay with a clean bottom-left lower-third."""
    img = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")

    font_main = FONTS.get("bold" if subtext else "regular", cfg.s(28 if not subtext else 30))
    font_sub = FONTS.get("regular", cfg.s(24))

    max_text_w = cfg.s(max_width_1080) - cfg.s(56)
    lines = wrap_text(draw, text, font_main, max_text_w)
    sub_lines = wrap_text(draw, subtext, font_sub, max_text_w) if subtext else []

    line_gap = cfg.s(6)
    line_heights = [text_size(draw, ln, font_main)[1] for ln in lines]
    line_widths = [text_size(draw, ln, font_main)[0] for ln in lines]
    sub_heights = [text_size(draw, ln, font_sub)[1] for ln in sub_lines]
    sub_widths = [text_size(draw, ln, font_sub)[0] for ln in sub_lines]

    content_w = max(line_widths + sub_widths, default=cfg.s(200))
    content_h = sum(line_heights) + max(0, len(lines) - 1) * line_gap
    if sub_lines:
        content_h += cfg.s(10) + sum(sub_heights) + max(0, len(sub_lines) - 1) * line_gap

    pad_left = cfg.s(26)
    pad_right = cfg.s(26)
    pad_y = cfg.s(16)

    x1 = cfg.s(44)
    y2 = cfg.height - cfg.s(bottom_margin_1080)
    y1 = y2 - content_h - pad_y * 2
    x2 = x1 + pad_left + content_w + pad_right

    draw.rounded_rectangle(
        [x1, y1, x2, y2],
        radius=cfg.s(12),
        fill=(*PANEL_ALT_RGB, 226),
        outline=(*BORDER_RGB, 215),
        width=max(1, cfg.s(1)),
    )
    # Subtle left accent bar
    bar_w = cfg.s(4)
    draw.rounded_rectangle(
        [x1 + cfg.s(8), y1 + cfg.s(10), x1 + cfg.s(8) + bar_w, y2 - cfg.s(10)],
        radius=max(1, cfg.s(2)),
        fill=(*accent, 245),
    )

    cur_y = y1 + pad_y
    text_x = x1 + pad_left
    for ln, lh in zip(lines, line_heights):
        bbox = draw.textbbox((0, 0), ln, font=font_main)
        draw.text((text_x - bbox[0], cur_y - bbox[1]), ln, font=font_main, fill=(*WHITE_RGB, 250))
        cur_y += lh + line_gap

    if sub_lines:
        cur_y += cfg.s(4)
        for ln, lh in zip(sub_lines, sub_heights):
            bbox = draw.textbbox((0, 0), ln, font=font_sub)
            draw.text((text_x - bbox[0], cur_y - bbox[1]), ln, font=font_sub, fill=(*MUTED_RGB, 245))
            cur_y += lh + line_gap

    return img


def draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    cfg: RenderConfig,
    accent: tuple[int, int, int],
    opacity: float,
    fill_rgb: tuple[int, int, int] = PANEL_RGB,
    text_rgb: tuple[int, int, int] = WHITE_RGB,
    pad_x_1080: int = 18,
    pad_y_1080: int = 10,
    min_width: int = 0,
) -> tuple[int, int]:
    """Draw a sleek bordered badge/chip at (x, y) and return (w, h)."""
    tw, th = text_size(draw, text, font)
    px = cfg.s(pad_x_1080)
    py = cfg.s(pad_y_1080)
    w = max(min_width, tw + px * 2 + cfg.s(10))
    h = th + py * 2
    if opacity <= 0.005:
        return w, h

    a_bg = int(228 * opacity)
    a_bd = int(210 * opacity)
    a_ac = int(245 * opacity)
    a_tx = int(252 * opacity)

    draw.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=cfg.s(10),
        fill=(*fill_rgb, a_bg),
        outline=(*accent, a_bd),
        width=max(1, cfg.s(1.5)),
    )
    bar_w = cfg.s(3.5)
    draw.rounded_rectangle(
        [x + cfg.s(7), y + cfg.s(8), x + cfg.s(7) + bar_w, y + h - cfg.s(8)],
        radius=max(1, cfg.s(2)),
        fill=(*accent, a_ac),
    )
    draw_text_centered_y(
        draw,
        x + px + cfg.s(6),
        y + h // 2,
        text,
        font,
        (*text_rgb, a_tx),
    )
    return w, h


# ---------------------------------------------------------------------------
# Scene renderers (Scenes 1 through 13)
# ---------------------------------------------------------------------------

def render_scene_01_hero(cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int) -> None:
    """Scene 1: thumbnail-hero.jpg Ken-Burns + clean lower title/subtitle."""
    img_path = REPO_ROOT / scene["image"]
    kb_w = cfg.width if cfg.preview else int(round(cfg.width * 1.08))
    kb_h = cfg.height if cfg.preview else int(round(cfg.height * 1.08))
    base_canvas = fit_image_on_dark_canvas(img_path, kb_w, kb_h, mode="cover")

    # Pre-render bottom dark gradient vignette + title/subtitle overlay
    grad_arr = np.zeros((cfg.height, cfg.width, 4), dtype=np.uint8)
    y_start = int(cfg.height * 0.68)
    ramp = np.linspace(0.0, 1.0, cfg.height - y_start, dtype=np.float32) ** 1.35
    grad_arr[y_start:, :, 0] = BG_RGB[0]
    grad_arr[y_start:, :, 1] = BG_RGB[1]
    grad_arr[y_start:, :, 2] = BG_RGB[2]
    grad_arr[y_start:, :, 3] = (ramp * 235.0).astype(np.uint8)[:, None]
    grad_overlay = Image.fromarray(grad_arr, mode="RGBA")

    title_overlay = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(title_overlay, "RGBA")
    font_title = FONTS.get("bold", cfg.s(64))
    font_sub = FONTS.get("regular", cfg.s(36))

    title_txt = scene["title"]
    sub_txt = scene["subtitle"]
    tw, th = text_size(tdraw, title_txt, font_title)
    sw, sh = text_size(tdraw, sub_txt, font_sub)

    pad_x = cfg.s(32)
    pad_y = cfg.s(22)
    gap = cfg.s(10)
    card_w = max(tw, sw) + pad_x * 2 + cfg.s(18)
    card_h = th + gap + sh + pad_y * 2

    cx1 = cfg.s(64)
    cy2 = cfg.height - cfg.s(44)
    cy1 = cy2 - card_h
    cx2 = cx1 + card_w

    tdraw.rounded_rectangle(
        [cx1, cy1, cx2, cy2],
        radius=cfg.s(14),
        fill=(*PANEL_ALT_RGB, 218),
        outline=(*BORDER_RGB, 210),
        width=max(1, cfg.s(1.5)),
    )
    tdraw.rounded_rectangle(
        [cx1 + cfg.s(12), cy1 + cfg.s(16), cx1 + cfg.s(18), cy2 - cfg.s(16)],
        radius=cfg.s(3),
        fill=(*CYAN_RGB, 245),
    )

    tx = cx1 + pad_x + cfg.s(6)
    ty = cy1 + pad_y
    tbbox = tdraw.textbbox((0, 0), title_txt, font=font_title)
    tdraw.text((tx - tbbox[0], ty - tbbox[1]), title_txt, font=font_title, fill=(*WHITE_RGB, 255))

    sy = ty + th + gap
    sbbox = tdraw.textbbox((0, 0), sub_txt, font=font_sub)
    tdraw.text((tx - sbbox[0], sy - sbbox[1]), sub_txt, font=font_sub, fill=(*CYAN_RGB, 245))

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            u = i / max(1, num_frames - 1)
            frame = ken_burns_frame(
                base_canvas,
                (cfg.width, cfg.height),
                u,
                zoom_start=1.00,
                zoom_end=1.06,
                pan_target=(0.56, 0.46),
                preview=cfg.preview,
            )
            composite_rgba(frame, grad_overlay, 1.0)
            op = fade_envelope(t, 0.45, fade_in=0.70)
            composite_rgba(frame, title_overlay, op)
            yield frame

    pipe_rgb_frames_to_mp4(cfg, out_path, num_frames, frames(), desc="scene 01 hero")


def render_scene_02_clip_caption(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 2: combined.mp4 clip with lower-third caption and persistent tag."""
    dur = num_frames / cfg.fps
    clip_path = REPO_ROOT / scene["video"]

    cap_png = cfg.tmp_dir / f"scene_{scene['id']:02d}_cap.png"
    tag_png = cfg.tmp_dir / "persistent_tag.png"
    build_lower_third_overlay(cfg, scene["caption"], accent=CYAN_RGB).save(cap_png)
    build_persistent_tag_overlay(cfg).save(tag_png)

    st_out = max(0.0, dur - SCENE_FADE_SEC)
    filter_complex = (
        f"[0:v]tpad=stop_mode=clone:stop_duration=20,"
        f"fps={cfg.fps},scale={cfg.width}:{cfg.height}:flags=lanczos,setsar=1,"
        f"trim=duration={dur:.4f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]format=rgba,fade=t=in:st=0.400:d=0.450:alpha=1[cap];"
        f"[v0][cap]overlay=0:0[v1];"
        f"[2:v]format=rgba[tag];"
        f"[v1][tag]overlay=0:0,"
        f"fade=t=in:st=0:d={SCENE_FADE_SEC:.4f},"
        f"fade=t=out:st={st_out:.4f}:d={SCENE_FADE_SEC:.4f},"
        f"format=yuv420p[vout]"
    )
    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{scene['clip_start']:.4f}",
        "-i", str(clip_path),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(cap_png),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(tag_png),
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-frames:v", str(num_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    run_ffmpeg(cmd, f"scene {scene['id']:02d} clip_caption")


def render_scene_03_tier1(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 3: TIER 1 · crash with sequential count-up badges over combined.mp4."""
    clip_path = REPO_ROOT / scene["video"]
    hud_h = cfg.s(220)
    font_hdr = FONTS.get("bold", cfg.s(28))
    font_badge = FONTS.get("bold", cfg.s(25))

    def hud_frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            hud = Image.new("RGBA", (cfg.width, hud_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(hud, "RGBA")

            # Header pill: TIER 1 · crash
            hdr_op = fade_envelope(t, 0.30, fade_in=0.40)
            hdr_x = cfg.s(44)
            hdr_y = hud_h - cfg.s(154)
            draw_pill(
                draw, hdr_x, hdr_y, scene["caption"], font_hdr, cfg,
                accent=AMBER_RGB, opacity=hdr_op, pad_x_1080=20, pad_y_1080=10,
            )

            # Sequential badges row below header
            row_y = hud_h - cfg.s(86)
            cur_x = hdr_x
            gap = cfg.s(16)

            # Badge 1: HAM restart < 12 ms (appears at 2.3 s, counts 0 -> 12 over 0.9 s)
            b1_op = fade_envelope(t, 2.3, fade_in=0.35)
            v1 = int(round(12 * ease_out_cubic((t - 2.3) / 0.9)))
            b1_txt = f"HAM restart < {v1} ms"
            # Measure at final text width so badge width does not jitter while counting
            b1_final_w, _ = text_size(draw, "HAM restart < 12 ms", font_badge)
            b1_min_w = b1_final_w + cfg.s(18) * 2 + cfg.s(10)
            w1, _ = draw_pill(
                draw, cur_x, row_y, b1_txt, font_badge, cfg,
                accent=CYAN_RGB, opacity=b1_op, min_width=b1_min_w,
            )
            cur_x += w1 + gap

            # Badge 2: LinkGuard driver heal 4 ms (appears at 5.2 s, counts 0 -> 4 over 0.7 s)
            b2_op = fade_envelope(t, 5.2, fade_in=0.35)
            v2 = int(round(4 * ease_out_cubic((t - 5.2) / 0.7)))
            b2_txt = f"LinkGuard driver heal {v2} ms"
            b2_final_w, _ = text_size(draw, "LinkGuard driver heal 4 ms", font_badge)
            b2_min_w = b2_final_w + cfg.s(18) * 2 + cfg.s(10)
            w2, _ = draw_pill(
                draw, cur_x, row_y, b2_txt, font_badge, cfg,
                accent=CYAN_RGB, opacity=b2_op, min_width=b2_min_w,
            )
            cur_x += w2 + gap

            # Badge 3: No reboot (appears at 8.0 s)
            b3_op = fade_envelope(t, 8.0, fade_in=0.40)
            draw_pill(
                draw, cur_x, row_y, "No reboot", font_badge, cfg,
                accent=GREEN_RGB, opacity=b3_op, text_rgb=GREEN_RGB,
            )

            if scene["show_tag"]:
                draw_persistent_tag_on(hud, cfg)
            yield hud

    pipe_clip_with_rgba_hud(
        cfg, clip_path, scene["clip_start"], out_path, num_frames, hud_h, hud_frames(),
        desc="scene 03 tier1_crash",
    )


def render_scene_04_tier2(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 4: TIER 2 · hang with count-up recovery badge over combined.mp4."""
    clip_path = REPO_ROOT / scene["video"]
    hud_h = cfg.s(220)
    font_hdr = FONTS.get("bold", cfg.s(28))
    font_badge = FONTS.get("regular", cfg.s(25))

    def hud_frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            hud = Image.new("RGBA", (cfg.width, hud_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(hud, "RGBA")

            hdr_x = cfg.s(44)
            hdr_y = hud_h - cfg.s(154)
            hdr_op = fade_envelope(t, 0.30, fade_in=0.40)
            draw_pill(
                draw, hdr_x, hdr_y, scene["caption"], font_hdr, cfg,
                accent=AMBER_RGB, opacity=hdr_op, pad_x_1080=20, pad_y_1080=10,
            )

            badge_op = fade_envelope(t, 1.50, fade_in=0.40)
            ms_val = int(round(300 * ease_out_cubic((t - 1.50) / 0.85)))
            badge_txt = (
                f"caught at {ms_val} ms → killed → restarted → control back in the air"
            )
            final_bw, _ = text_size(
                draw,
                "caught at 300 ms → killed → restarted → control back in the air",
                font_badge,
            )
            row_y = hud_h - cfg.s(86)
            draw_pill(
                draw, hdr_x, row_y, badge_txt, font_badge, cfg,
                accent=CYAN_RGB, opacity=badge_op,
                min_width=final_bw + cfg.s(18) * 2 + cfg.s(10),
            )

            if scene["show_tag"]:
                draw_persistent_tag_on(hud, cfg)
            yield hud

    pipe_clip_with_rgba_hud(
        cfg, clip_path, scene["clip_start"], out_path, num_frames, hud_h, hud_frames(),
        desc="scene 04 tier2_hang",
    )


def render_scene_05_tier3(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 5: TIER 3 · whole-guest stall with animated timeline bar synced to bite."""
    clip_path = REPO_ROOT / scene["video"]
    hud_h = cfg.s(250)
    font_hdr = FONTS.get("bold", cfg.s(28))
    font_mark = FONTS.get("bold", cfg.s(22))
    font_mono = FONTS.get("mono", cfg.s(18))

    bite_t = float(scene.get("bite_offset_s", 3.0))
    fill_start_t = max(0.6, bite_t - 1.0)
    fill_dur_s = bite_t - fill_start_t  # ~1.0 s real-time fill right into the bite

    def hud_frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            hud = Image.new("RGBA", (cfg.width, hud_h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(hud, "RGBA")

            card_op = fade_envelope(t, 0.35, fade_in=0.45)
            if card_op > 0.005:
                x1 = cfg.s(44)
                x2 = cfg.s(1220)
                y2 = hud_h - cfg.s(26)
                y1 = y2 - cfg.s(176)

                draw.rounded_rectangle(
                    [x1, y1, x2, y2],
                    radius=cfg.s(14),
                    fill=(*PANEL_ALT_RGB, int(230 * card_op)),
                    outline=(*BORDER_RGB, int(220 * card_op)),
                    width=max(1, cfg.s(1.5)),
                )
                draw.rounded_rectangle(
                    [x1 + cfg.s(10), y1 + cfg.s(12), x1 + cfg.s(14), y2 - cfg.s(12)],
                    radius=cfg.s(2),
                    fill=(*RED_RGB, int(245 * card_op)),
                )

                # Title row
                draw_text_centered_y(
                    draw, x1 + cfg.s(30), y1 + cfg.s(32),
                    scene["caption"], font_hdr, (*WHITE_RGB, int(252 * card_op)),
                )

                # Progress track (0 ms .. 1000 ms)
                tx1 = x1 + cfg.s(32)
                tx2 = x2 - cfg.s(32)
                ty = y1 + cfg.s(82)
                th = cfg.s(12)
                track_w = tx2 - tx1

                draw.rounded_rectangle(
                    [tx1, ty, tx2, ty + th],
                    radius=cfg.s(6),
                    fill=(30, 41, 59, int(240 * card_op)),
                )

                frac = clamp01((t - fill_start_t) / max(0.05, fill_dur_s))
                if frac > 0.001:
                    fw = max(cfg.s(10), int(round(track_w * frac)))
                    # Amber up to 0.95, crisp red on bite
                    bar_col = RED_RGB if frac >= 0.98 else AMBER_RGB
                    draw.rounded_rectangle(
                        [tx1, ty, tx1 + fw, ty + th],
                        radius=cfg.s(6),
                        fill=(*bar_col, int(245 * card_op)),
                    )

                # Marker 1: 300 ms safe descent (at 30% of track)
                m1_x = tx1 + int(round(track_w * 0.30))
                m1_lit = smoothstep((frac - 0.27) / 0.06)
                m1_alpha = int((0.35 + 0.65 * m1_lit) * 250 * card_op)
                m1_col = AMBER_RGB if m1_lit > 0.3 else MUTED_RGB

                draw.line(
                    [(m1_x, ty - cfg.s(8)), (m1_x, ty + th + cfg.s(14))],
                    fill=(*m1_col, m1_alpha),
                    width=max(2, cfg.s(2)),
                )
                m1_label = "300 ms safe descent"
                m1_w, m1_h = text_size(draw, m1_label, font_mark)
                m1_bx = m1_x - cfg.s(24)
                m1_by = ty + th + cfg.s(18)
                draw.rounded_rectangle(
                    [m1_bx, m1_by, m1_bx + m1_w + cfg.s(24), m1_by + m1_h + cfg.s(14)],
                    radius=cfg.s(8),
                    fill=(*PANEL_RGB, int(220 * card_op)),
                    outline=(*m1_col, m1_alpha),
                    width=max(1, cfg.s(1.5)),
                )
                draw_text_centered_y(
                    draw, m1_bx + cfg.s(12), m1_by + (m1_h + cfg.s(14)) // 2,
                    m1_label, font_mark,
                    (*(WHITE_RGB if m1_lit > 0.3 else MUTED_RGB), m1_alpha),
                )

                # Marker 2: 1.0 s i6300esb watchdog BITE (at 100% of track)
                m2_x = tx2
                m2_lit = smoothstep((frac - 0.95) / 0.05)
                m2_alpha = int((0.35 + 0.65 * m2_lit) * 250 * card_op)
                m2_col = RED_RGB if m2_lit > 0.3 else MUTED_RGB

                draw.line(
                    [(m2_x, ty - cfg.s(8)), (m2_x, ty + th + cfg.s(14))],
                    fill=(*m2_col, m2_alpha),
                    width=max(2, cfg.s(2)),
                )
                m2_label = "1.0 s i6300esb watchdog BITE"
                m2_w, m2_h = text_size(draw, m2_label, font_mark)
                m2_bx = tx2 - (m2_w + cfg.s(24))
                m2_by = ty + th + cfg.s(18)
                draw.rounded_rectangle(
                    [m2_bx, m2_by, tx2, m2_by + m2_h + cfg.s(14)],
                    radius=cfg.s(8),
                    fill=(*PANEL_RGB, int(225 * card_op)),
                    outline=(*m2_col, m2_alpha),
                    width=max(1, cfg.s(1.5)),
                )
                draw_text_centered_y(
                    draw, m2_bx + cfg.s(12), m2_by + (m2_h + cfg.s(14)) // 2,
                    m2_label, font_mark,
                    (*(WHITE_RGB if m2_lit > 0.3 else MUTED_RGB), m2_alpha),
                )

                # Subtle elapsed readout in top-right of card (0.00 s -> 1.00 s)
                elapsed_s = frac * 1.0
                el_txt = f"{elapsed_s:.2f} s"
                ew, _ = text_size(draw, el_txt, font_mono)
                draw_text_centered_y(
                    draw, tx2 - ew, y1 + cfg.s(32),
                    el_txt, font_mono,
                    (*(RED_RGB if frac >= 0.98 else AMBER_RGB), int(230 * card_op)),
                )

            if scene["show_tag"]:
                draw_persistent_tag_on(hud, cfg)
            yield hud

    pipe_clip_with_rgba_hud(
        cfg, clip_path, scene["clip_start"], out_path, num_frames, hud_h, hud_frames(),
        desc="scene 05 tier3_stall",
    )


def render_scene_06_reboot_banner(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 6: combined.mp4 from 1:01 (holds last frame if needed), crossfade to banner."""
    dur = num_frames / cfg.fps
    clip_path = REPO_ROOT / scene["video"]
    banner_path = REPO_ROOT / scene["banner_image"]
    tail_s = min(float(scene.get("banner_tail_s", 3.0)), max(0.8, dur - 0.5))
    banner_start = max(0.0, dur - tail_s)
    banner_fade = min(0.80, tail_s * 0.4)

    cap_png = cfg.tmp_dir / f"scene_{scene['id']:02d}_cap.png"
    tag_png = cfg.tmp_dir / "persistent_tag.png"
    build_lower_third_overlay(cfg, scene["caption"], accent=GREEN_RGB).save(cap_png)
    build_persistent_tag_overlay(cfg).save(tag_png)

    st_out = max(0.0, dur - SCENE_FADE_SEC)
    filter_complex = (
        f"[0:v]tpad=stop_mode=clone:stop_duration=25,"
        f"fps={cfg.fps},scale={cfg.width}:{cfg.height}:flags=lanczos,setsar=1,"
        f"trim=duration={dur:.4f},setpts=PTS-STARTPTS[v0];"
        f"[1:v]scale={cfg.width}:{cfg.height}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={cfg.width}:{cfg.height}:(ow-iw)/2:(oh-ih)/2:color=0x0b0f14,setsar=1,"
        f"format=rgba,fade=t=in:st={banner_start:.4f}:d={banner_fade:.4f}:alpha=1[banner];"
        f"[v0][banner]overlay=0:0[v1];"
        f"[2:v]format=rgba,fade=t=in:st=0.400:d=0.450:alpha=1[cap];"
        f"[v1][cap]overlay=0:0[v2];"
        f"[3:v]format=rgba[tag];"
        f"[v2][tag]overlay=0:0,"
        f"fade=t=in:st=0:d={SCENE_FADE_SEC:.4f},"
        f"fade=t=out:st={st_out:.4f}:d={SCENE_FADE_SEC:.4f},"
        f"format=yuv420p[vout]"
    )
    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{scene['clip_start']:.4f}",
        "-i", str(clip_path),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(banner_path),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(cap_png),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(tag_png),
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-frames:v", str(num_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    run_ffmpeg(cmd, "scene 06 reboot_banner")


def _render_gif_segment(
    cfg: RenderConfig,
    gif_path: Path,
    out_path: Path,
    num_frames: int,
    caption_text: str,
    accent: tuple[int, int, int],
    show_tag: bool,
    fade_in: float,
    fade_out: float,
    cap_fade_in_start: float = 0.35,
    cap_fade_in_dur: float = 0.40,
    desc: str = "gif segment",
) -> None:
    """Render a looping GIF centered on the dark background with caption & tag."""
    dur = num_frames / cfg.fps
    box_w = cfg.s(1792)
    box_h = cfg.s(880)
    box_y = cfg.s(42)

    cap_png = cfg.tmp_dir / f"{out_path.stem}_cap.png"
    tag_png = cfg.tmp_dir / "persistent_tag.png"
    build_lower_third_overlay(cfg, caption_text, accent=accent).save(cap_png)
    build_persistent_tag_overlay(cfg).save(tag_png)

    cap_filter = "format=rgba"
    if cap_fade_in_dur > 0:
        cap_filter += f",fade=t=in:st={cap_fade_in_start:.4f}:d={cap_fade_in_dur:.4f}:alpha=1"

    fade_parts: list[str] = []
    if fade_in > 0:
        fade_parts.append(f"fade=t=in:st=0:d={fade_in:.4f}")
    if fade_out > 0:
        st_out = max(0.0, dur - fade_out)
        fade_parts.append(f"fade=t=out:st={st_out:.4f}:d={fade_out:.4f}")
    fade_parts.append("format=yuv420p")
    tail_vf = ",".join(fade_parts)

    inputs = [
        "-stream_loop", "-1", "-ignore_loop", "1", "-i", str(gif_path),
        "-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(cap_png),
    ]

    if show_tag:
        inputs += ["-r", str(cfg.fps), "-loop", "1", "-t", f"{dur:.4f}", "-i", str(tag_png)]
        filter_complex = (
            f"color=c=0x0b0f14:s={cfg.width}x{cfg.height}:r={cfg.fps}:d={dur:.4f}[bg];"
            f"[0:v]fps={cfg.fps},format=rgba,"
            f"scale={box_w}:{box_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[gif];"
            f"[bg][gif]overlay=x=({cfg.width}-overlay_w)/2:y={box_y}+({box_h}-overlay_h)/2:shortest=1[v0];"
            f"[1:v]{cap_filter}[cap];"
            f"[v0][cap]overlay=0:0[v1];"
            f"[2:v]format=rgba[tag];"
            f"[v1][tag]overlay=0:0,{tail_vf}[vout]"
        )
    else:
        filter_complex = (
            f"color=c=0x0b0f14:s={cfg.width}x{cfg.height}:r={cfg.fps}:d={dur:.4f}[bg];"
            f"[0:v]fps={cfg.fps},format=rgba,"
            f"scale={box_w}:{box_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[gif];"
            f"[bg][gif]overlay=x=({cfg.width}-overlay_w)/2:y={box_y}+({box_h}-overlay_h)/2:shortest=1[v0];"
            f"[1:v]{cap_filter}[cap];"
            f"[v0][cap]overlay=0:0,{tail_vf}[vout]"
        )

    cmd = [
        cfg.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "[vout]",
        "-frames:v", str(num_frames),
        *encode_video_args(cfg),
        str(out_path),
    ]
    run_ffmpeg(cmd, desc)


def render_scene_07_codelab(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 7: title -> 04-width-mismatch (~8 s) -> 05-ecam-trace-diff (~7 s) -> 01-wrong-vs-right.gif."""
    dur = num_frames / cfg.fps
    xfade_frames = min(12, max(4, num_frames // 20))
    xfade_s = xfade_frames / cfg.fps

    # Allocate sub-timings cleanly while adapting if total duration is edited
    title_s = min(1.8, dur * 0.09)
    mismatch_s = min(8.0, dur * 0.36)
    diff_s = min(6.7, dur * 0.30)
    stills_end_s = min(dur - 2.0, title_s + mismatch_s + diff_s)
    stills_offset_frames = max(xfade_frames + 1, round(stills_end_s * cfg.fps))
    stills_frames = stills_offset_frames + xfade_frames + 2
    gif_frames = max(xfade_frames + 2, num_frames - stills_offset_frames + 2)

    # Prepare title card + two high-res diagrams fitted with margins on dark background
    title_card = make_dark_grid_bg(cfg, glow_center=(0.5, 0.45), glow_rgb=CYAN_RGB, glow_strength=0.08)
    tdraw = ImageDraw.Draw(title_card, "RGBA")
    f_title = FONTS.get("bold", cfg.s(62))
    draw_text_centered(
        tdraw, cfg.width // 2, cfg.height // 2 - cfg.s(12),
        scene["title"], f_title, (*WHITE_RGB, 255),
    )
    bar_w = cfg.s(120)
    tdraw.rounded_rectangle(
        [
            cfg.width // 2 - bar_w // 2,
            cfg.height // 2 + cfg.s(46),
            cfg.width // 2 + bar_w // 2,
            cfg.height // 2 + cfg.s(51),
        ],
        radius=cfg.s(3),
        fill=(*CYAN_RGB, 235),
    )

    kb_scale = 1.0 if cfg.preview else 1.06
    kb_w = int(round(cfg.width * kb_scale))
    kb_h = int(round(cfg.height * kb_scale))
    margins = (
        int(round(cfg.s(56) * kb_scale)),
        int(round(cfg.s(36) * kb_scale)),
        int(round(cfg.s(56) * kb_scale)),
        int(round(cfg.s(138) * kb_scale)),
    )
    canvas_04 = fit_image_on_dark_canvas(
        REPO_ROOT / scene["img_mismatch"], kb_w, kb_h, mode="contain", margins=margins
    )
    canvas_05 = fit_image_on_dark_canvas(
        REPO_ROOT / scene["img_diff"], kb_w, kb_h, mode="contain", margins=margins
    )

    cap1 = build_lower_third_overlay(cfg, scene["captions"][0], accent=AMBER_RGB)
    cap2 = build_lower_third_overlay(cfg, scene["captions"][1], accent=RED_RGB)
    cap3 = build_lower_third_overlay(cfg, scene["captions"][2], accent=GREEN_RGB)
    tag_ov = build_persistent_tag_overlay(cfg)

    t1 = title_s
    t2 = title_s + mismatch_s
    t1_mid = t1 + mismatch_s * 0.5
    xf_in = 0.40
    t1_start = max(0.0, t1 - xf_in)
    t2_start = max(t1, t2 - xf_in)
    span04 = max(0.1, t2 - t1_start)
    span05 = max(0.1, (stills_frames / cfg.fps) - t2_start)

    def stills_iter() -> Iterator[Image.Image]:
        for i in range(stills_frames):
            t = i / cfg.fps
            if t < t1_start:
                frame = title_card.copy()
            elif t < t1:
                u_xf = smoothstep((t - t1_start) / xf_in)
                u04 = clamp01((t - t1_start) / span04)
                f04 = ken_burns_frame(
                    canvas_04, (cfg.width, cfg.height), u04,
                    zoom_start=1.00, zoom_end=1.045, pan_target=(0.52, 0.48),
                    preview=cfg.preview,
                )
                frame = Image.blend(title_card, f04, u_xf)
            elif t < t2_start:
                u04 = clamp01((t - t1_start) / span04)
                frame = ken_burns_frame(
                    canvas_04, (cfg.width, cfg.height), u04,
                    zoom_start=1.00, zoom_end=1.045, pan_target=(0.52, 0.48),
                    preview=cfg.preview,
                )
            elif t < t2:
                u_xf = smoothstep((t - t2_start) / xf_in)
                u04 = clamp01((t - t1_start) / span04)
                u05 = clamp01((t - t2_start) / span05)
                f04 = ken_burns_frame(
                    canvas_04, (cfg.width, cfg.height), u04,
                    zoom_start=1.00, zoom_end=1.045, pan_target=(0.52, 0.48),
                    preview=cfg.preview,
                )
                f05 = ken_burns_frame(
                    canvas_05, (cfg.width, cfg.height), u05,
                    zoom_start=1.00, zoom_end=1.045, pan_target=(0.48, 0.48),
                    preview=cfg.preview,
                )
                frame = Image.blend(f04, f05, u_xf)
            else:
                u05 = clamp01((t - t2_start) / span05)
                frame = ken_burns_frame(
                    canvas_05, (cfg.width, cfg.height), u05,
                    zoom_start=1.00, zoom_end=1.045, pan_target=(0.48, 0.48),
                    preview=cfg.preview,
                )

            # Captions
            composite_rgba(frame, cap1, fade_envelope(t, t1 + 0.10, 0.35, t1_mid - 0.25, 0.25))
            composite_rgba(frame, cap2, fade_envelope(t, t1_mid + 0.05, 0.35, t2 - 0.30, 0.25))
            composite_rgba(frame, cap3, fade_envelope(t, t2 + 0.10, 0.35))
            if scene["show_tag"] and t >= t1 - xf_in:
                tag_a = smoothstep((t - (t1 - xf_in)) / xf_in) if t < t1 else 1.0
                composite_rgba(frame, tag_ov, tag_a)
            yield frame

    seg_stills = cfg.tmp_dir / "scene_07_stills.mp4"
    seg_gif = cfg.tmp_dir / "scene_07_gif.mp4"

    pipe_rgb_frames_to_mp4(
        cfg, seg_stills, stills_frames, stills_iter(),
        desc="scene 07 stills", fade_in=0.0, fade_out=0.0,
    )
    _render_gif_segment(
        cfg,
        REPO_ROOT / scene["gif_compare"],
        seg_gif,
        gif_frames,
        caption_text=scene["captions"][2],
        accent=GREEN_RGB,
        show_tag=scene["show_tag"],
        fade_in=0.0,
        fade_out=0.0,
        cap_fade_in_start=0.0,
        cap_fade_in_dur=0.0,  # already visible across the crossfade
        desc="scene 07 gif",
    )
    xfade_two_segments(
        cfg,
        seg_stills,
        seg_gif,
        out_path,
        offset_s=stills_offset_frames / cfg.fps,
        xfade_dur_s=xfade_s,
        total_frames=num_frames,
        desc="scene 07 xfade",
    )


def render_scene_08_gif_pair(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 8: 03-wrong-way-crash.gif (first half) -> 06-right-way-recovery.gif (second half)."""
    xfade_frames = min(12, max(4, num_frames // 20))
    half_frames = num_frames // 2
    seg_a_frames = half_frames + xfade_frames + 2
    seg_b_frames = num_frames - half_frames + 2

    seg_a = cfg.tmp_dir / "scene_08_a.mp4"
    seg_b = cfg.tmp_dir / "scene_08_b.mp4"

    _render_gif_segment(
        cfg,
        REPO_ROOT / scene["gif_first"],
        seg_a,
        seg_a_frames,
        caption_text=scene["caption_first"],
        accent=RED_RGB,
        show_tag=scene["show_tag"],
        fade_in=0.0,
        fade_out=0.0,
        cap_fade_in_start=0.30,
        cap_fade_in_dur=0.40,
        desc="scene 08 gif_first",
    )
    _render_gif_segment(
        cfg,
        REPO_ROOT / scene["gif_second"],
        seg_b,
        seg_b_frames,
        caption_text=scene["caption_second"],
        accent=GREEN_RGB,
        show_tag=scene["show_tag"],
        fade_in=0.0,
        fade_out=0.0,
        cap_fade_in_start=0.15,
        cap_fade_in_dur=0.35,
        desc="scene 08 gif_second",
    )
    xfade_two_segments(
        cfg,
        seg_a,
        seg_b,
        out_path,
        offset_s=half_frames / cfg.fps,
        xfade_dur_s=xfade_frames / cfg.fps,
        total_frames=num_frames,
        desc="scene 08 xfade",
    )


def render_scene_09_least_privilege(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 9: 07-least-privilege-layers.png Ken-Burns + caption chips appearing one by one."""
    kb_scale = 1.0 if cfg.preview else 1.06
    kb_w = int(round(cfg.width * kb_scale))
    kb_h = int(round(cfg.height * kb_scale))
    margins = (
        int(round(cfg.s(54) * kb_scale)),
        int(round(cfg.s(28) * kb_scale)),
        int(round(cfg.s(54) * kb_scale)),
        int(round(cfg.s(158) * kb_scale)),
    )
    base_canvas = fit_image_on_dark_canvas(
        REPO_ROOT / scene["image"], kb_w, kb_h, mode="contain", margins=margins
    )
    tag_ov = build_persistent_tag_overlay(cfg)

    chips: list[str] = scene["chips"]
    font_chip = FONTS.get("bold", cfg.s(22))

    # Pre-compute wrapped 2-row layout for chips in bottom-left (clear of bottom-right tag)
    dummy = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
    ddraw = ImageDraw.Draw(dummy, "RGBA")
    max_x = cfg.s(1340)
    start_x = cfg.s(44)
    gap_x = cfg.s(14)
    gap_y = cfg.s(12)

    chip_specs: list[tuple[str, int, int, int, int, tuple[int, int, int]]] = []
    accents = [CYAN_RGB, CYAN_RGB, GREEN_RGB, CYAN_RGB, MUTED_RGB, GREEN_RGB]
    rows: list[list[tuple[str, int, int, tuple[int, int, int]]]] = [[]]
    cur_w = 0
    for idx, label in enumerate(chips):
        tw, th = text_size(ddraw, label, font_chip)
        pw = tw + cfg.s(36) + cfg.s(10)
        ph = th + cfg.s(18)
        if rows[-1] and start_x + cur_w + pw > max_x:
            rows.append([])
            cur_w = 0
        rows[-1].append((label, pw, ph, accents[idx % len(accents)]))
        cur_w += pw + gap_x

    total_h = sum(max(item[2] for item in r) for r in rows) + gap_y * max(0, len(rows) - 1)
    y_cursor = cfg.height - cfg.s(24) - total_h
    for r in rows:
        x_cursor = start_x
        row_h = max(item[2] for item in r)
        for label, pw, ph, acc in r:
            chip_specs.append((label, x_cursor, y_cursor, pw, ph, acc))
            x_cursor += pw + gap_x
        y_cursor += row_h + gap_y

    dur = num_frames / cfg.fps
    chip_step = min(1.45, max(0.7, (dur - 2.6) / max(1, len(chips))))

    # Pre-render each individual chip onto an RGBA overlay for fast compositing
    chip_overlays: list[tuple[float, Image.Image]] = []
    for idx, (label, cx, cy, _pw, _ph, acc) in enumerate(chip_specs):
        ov = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
        cdraw = ImageDraw.Draw(ov, "RGBA")
        draw_pill(
            cdraw, cx, cy, label, font_chip, cfg,
            accent=acc, opacity=1.0, pad_x_1080=18, pad_y_1080=9,
        )
        chip_overlays.append((0.60 + idx * chip_step, ov))

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            u = i / max(1, num_frames - 1)
            frame = ken_burns_frame(
                base_canvas, (cfg.width, cfg.height), u,
                zoom_start=1.00, zoom_end=1.05, pan_target=(0.50, 0.44),
                preview=cfg.preview,
            )
            for t_start, ov in chip_overlays:
                op = fade_envelope(t, t_start, fade_in=0.45)
                composite_rgba(frame, ov, op)
            if scene["show_tag"]:
                composite_rgba(frame, tag_ov, 1.0)
            yield frame

    pipe_rgb_frames_to_mp4(cfg, out_path, num_frames, frames(), desc="scene 09 least_privilege")


def render_scene_10_blackbox(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 10: 12 s shot-blackbox-autopsy.png then shot-traceprinter-judge.png, slow zoom."""
    dur = num_frames / cfg.fps
    split_s = min(float(scene.get("first_dur_s", 12.0)), dur - 2.0)
    xf_s = 0.55

    kb_scale = 1.0 if cfg.preview else 1.06
    kb_w = int(round(cfg.width * kb_scale))
    kb_h = int(round(cfg.height * kb_scale))
    canvas_a = fit_image_on_dark_canvas(REPO_ROOT / scene["img_first"], kb_w, kb_h, mode="contain")
    canvas_b = fit_image_on_dark_canvas(REPO_ROOT / scene["img_second"], kb_w, kb_h, mode="contain")

    caps = [
        build_lower_third_overlay(cfg, scene["captions"][0], accent=CYAN_RGB),
        build_lower_third_overlay(cfg, scene["captions"][1], accent=CYAN_RGB),
        build_lower_third_overlay(cfg, scene["captions"][2], accent=GREEN_RGB),
        build_lower_third_overlay(cfg, scene["captions"][3], accent=GREEN_RGB),
    ]
    tag_ov = build_persistent_tag_overlay(cfg)

    half_a = split_s * 0.5
    half_b = split_s + (dur - split_s) * 0.5
    a_end = split_s + xf_s * 0.5
    b_start = split_s - xf_s * 0.5
    span_a = max(0.1, a_end)
    span_b = max(0.1, dur - b_start)

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            if t < b_start:
                ua = clamp01(t / span_a)
                frame = ken_burns_frame(
                    canvas_a, (cfg.width, cfg.height), ua,
                    zoom_start=1.00, zoom_end=1.06, pan_target=(0.62, 0.48),
                    preview=cfg.preview,
                )
            elif t < a_end:
                u_xf = smoothstep((t - b_start) / xf_s)
                ua = clamp01(t / span_a)
                ub = clamp01((t - b_start) / span_b)
                fa = ken_burns_frame(
                    canvas_a, (cfg.width, cfg.height), ua,
                    zoom_start=1.00, zoom_end=1.06, pan_target=(0.62, 0.48),
                    preview=cfg.preview,
                )
                fb = ken_burns_frame(
                    canvas_b, (cfg.width, cfg.height), ub,
                    zoom_start=1.00, zoom_end=1.06, pan_target=(0.38, 0.44),
                    preview=cfg.preview,
                )
                frame = Image.blend(fa, fb, u_xf)
            else:
                ub = clamp01((t - b_start) / span_b)
                frame = ken_burns_frame(
                    canvas_b, (cfg.width, cfg.height), ub,
                    zoom_start=1.00, zoom_end=1.06, pan_target=(0.38, 0.44),
                    preview=cfg.preview,
                )

            composite_rgba(frame, caps[0], fade_envelope(t, 0.35, 0.40, half_a - 0.25, 0.30))
            composite_rgba(frame, caps[1], fade_envelope(t, half_a + 0.15, 0.40, split_s - 0.30, 0.30))
            composite_rgba(frame, caps[2], fade_envelope(t, split_s + 0.25, 0.40, half_b - 0.25, 0.30))
            composite_rgba(frame, caps[3], fade_envelope(t, half_b + 0.15, 0.40, dur - 0.45, 0.30))
            if scene["show_tag"]:
                composite_rgba(frame, tag_ov, 1.0)
            yield frame

    pipe_rgb_frames_to_mp4(cfg, out_path, num_frames, frames(), desc="scene 10 blackbox")


def render_scene_11_evidence(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 11: Dark Evidence card with 4 sequential count-up counters + mono line."""
    bg = make_dark_grid_bg(cfg, glow_center=(0.5, 0.42), glow_rgb=GREEN_RGB, glow_strength=0.065)
    counters = scene["counters"]
    mono_line: str = scene["mono_line"]

    font_num = FONTS.get("bold", cfg.s(76))
    font_den = FONTS.get("regular", cfg.s(44))
    font_lbl = FONTS.get("regular", cfg.s(30))
    font_mono = FONTS.get("mono_bold", cfg.s(30))

    # 2x2 grid geometry
    card_w = cfg.s(720)
    card_h = cfg.s(260)
    gap_x = cfg.s(48)
    gap_y = cfg.s(40)
    grid_w = card_w * 2 + gap_x
    grid_h = card_h * 2 + gap_y
    gx0 = (cfg.width - grid_w) // 2
    gy0 = cfg.s(150)

    # Timings: each counter takes ~2.5 s beat
    start_times = [0.4, 2.9, 5.4, 7.9]
    count_durs = [1.8, 1.2, 1.1, 1.5]
    mono_start = 10.6

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            frame = bg.copy()
            ov = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
            draw = ImageDraw.Draw(ov, "RGBA")

            for idx, (target, denom_str, label, accent) in enumerate(counters):
                t0 = start_times[idx]
                cdur = count_durs[idx]
                op = fade_envelope(t, t0, fade_in=0.40)
                if op <= 0.005:
                    continue

                col = idx % 2
                row = idx // 2
                x1 = gx0 + col * (card_w + gap_x)
                y1 = gy0 + row * (card_h + gap_y)
                # Subtle upward settle on entrance
                slide = int(round((1.0 - ease_out_cubic((t - t0) / 0.5)) * cfg.s(14)))
                y1 += slide
                x2 = x1 + card_w
                y2 = y1 + card_h

                draw.rounded_rectangle(
                    [x1, y1, x2, y2],
                    radius=cfg.s(16),
                    fill=(*PANEL_RGB, int(238 * op)),
                    outline=(*BORDER_RGB, int(225 * op)),
                    width=max(1, cfg.s(1.5)),
                )
                # Top accent hairline
                draw.rounded_rectangle(
                    [x1 + cfg.s(24), y1 + cfg.s(2), x2 - cfg.s(24), y1 + cfg.s(6)],
                    radius=cfg.s(2),
                    fill=(*accent, int(240 * op)),
                )

                u_cnt = ease_out_cubic((t - t0) / cdur)
                val = int(round(target * u_cnt))
                num_str = f"{val}"
                slash_str = f" / {denom_str}"

                nw, _ = text_size(draw, num_str, font_num)
                dw, _ = text_size(draw, slash_str, font_den)
                total_w = nw + dw
                nx = x1 + (card_w - total_w) // 2
                ny = y1 + cfg.s(94)

                draw_text_centered_y(draw, nx, ny, num_str, font_num, (*accent, int(255 * op)))
                draw_text_centered_y(
                    draw, nx + nw, ny + cfg.s(8), slash_str, font_den,
                    (*MUTED_RGB, int(235 * op)),
                )
                draw_text_centered(
                    draw, x1 + card_w // 2, y1 + cfg.s(182), label, font_lbl,
                    (*WHITE_RGB, int(245 * op)),
                )

                # Thin progress bar at bottom of card
                bx1 = x1 + cfg.s(40)
                bx2 = x2 - cfg.s(40)
                by = y2 - cfg.s(24)
                bh = cfg.s(5)
                draw.rounded_rectangle(
                    [bx1, by, bx2, by + bh],
                    radius=cfg.s(3),
                    fill=(30, 41, 59, int(210 * op)),
                )
                bw = max(cfg.s(6), int(round((bx2 - bx1) * u_cnt)))
                draw.rounded_rectangle(
                    [bx1, by, bx1 + bw, by + bh],
                    radius=cfg.s(3),
                    fill=(*accent, int(235 * op)),
                )

            # Mono command bar below the 2x2 grid
            m_op = fade_envelope(t, mono_start, fade_in=0.55)
            if m_op > 0.005:
                m_slide = int(round((1.0 - ease_out_cubic((t - mono_start) / 0.55)) * cfg.s(12)))
                mw, mh = text_size(draw, mono_line, font_mono)
                box_w = mw + cfg.s(68)
                box_h = mh + cfg.s(34)
                mx1 = (cfg.width - box_w) // 2
                my1 = gy0 + grid_h + cfg.s(72) + m_slide
                draw.rounded_rectangle(
                    [mx1, my1, mx1 + box_w, my1 + box_h],
                    radius=cfg.s(12),
                    fill=(*PANEL_ALT_RGB, int(240 * m_op)),
                    outline=(*CYAN_RGB, int(190 * m_op)),
                    width=max(1, cfg.s(1.5)),
                )
                # Split highlight for "./tether judge" vs "  — no QNX licence needed"
                cmd_part = "./tether judge"
                rest_part = mono_line[len(cmd_part):]
                cw, _ = text_size(draw, cmd_part, font_mono)
                tx = mx1 + (box_w - mw) // 2
                cy = my1 + box_h // 2
                draw_text_centered_y(draw, tx, cy, cmd_part, font_mono, (*GREEN_RGB, int(255 * m_op)))
                draw_text_centered_y(draw, tx + cw, cy, rest_part, font_mono, (*WHITE_RGB, int(245 * m_op)))

            composite_rgba(frame, ov, 1.0)
            yield frame

    pipe_rgb_frames_to_mp4(cfg, out_path, num_frames, frames(), desc="scene 11 evidence_card")


def render_scene_12_sofie(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 12: Dark SOFIE card with sequential reveals and 'AI warns. Hardware decides.'"""
    bg = make_dark_grid_bg(cfg, glow_center=(0.35, 0.30), glow_rgb=CYAN_RGB, glow_strength=0.075)
    title: str = scene["title"]
    lines: list[str] = scene["lines"]
    final_line: str = scene["final_line"]

    font_title = FONTS.get("bold", cfg.s(54))
    font_big_metric = FONTS.get("bold", cfg.s(42))
    font_line = FONTS.get("regular", cfg.s(34))
    font_caveat = FONTS.get("regular", cfg.s(28))
    font_final = FONTS.get("bold", cfg.s(62))

    left_x = cfg.s(180)
    max_card_w = cfg.width - left_x * 2

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            frame = bg.copy()
            ov = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
            draw = ImageDraw.Draw(ov, "RGBA")

            # Title
            t_op = fade_envelope(t, 0.30, fade_in=0.50)
            if t_op > 0.005:
                draw_text_centered_y(
                    draw, left_x, cfg.s(175), title, font_title, (*WHITE_RGB, int(255 * t_op))
                )
                draw.rounded_rectangle(
                    [left_x, cfg.s(222), left_x + cfg.s(150), cfg.s(227)],
                    radius=cfg.s(3),
                    fill=(*CYAN_RGB, int(235 * t_op)),
                )

            # Line 1: "0.4 µs per window"
            l1_op = fade_envelope(t, 1.60, fade_in=0.50)
            if l1_op > 0.005:
                sl = int(round((1.0 - ease_out_cubic((t - 1.60) / 0.50)) * cfg.s(12)))
                y1 = cfg.s(290) + sl
                h1 = cfg.s(96)
                draw.rounded_rectangle(
                    [left_x, y1, left_x + max_card_w, y1 + h1],
                    radius=cfg.s(14),
                    fill=(*PANEL_RGB, int(235 * l1_op)),
                    outline=(*BORDER_RGB, int(220 * l1_op)),
                    width=max(1, cfg.s(1.5)),
                )
                draw.rounded_rectangle(
                    [left_x + cfg.s(10), y1 + cfg.s(16), left_x + cfg.s(15), y1 + h1 - cfg.s(16)],
                    radius=cfg.s(3),
                    fill=(*CYAN_RGB, int(245 * l1_op)),
                )
                draw_text_centered_y(
                    draw, left_x + cfg.s(38), y1 + h1 // 2,
                    lines[0], font_big_metric, (*CYAN_RGB, int(255 * l1_op)),
                )

            # Line 2: "warns ~3 s before a gradual-stall bite"
            l2_op = fade_envelope(t, 4.50, fade_in=0.50)
            if l2_op > 0.005:
                sl = int(round((1.0 - ease_out_cubic((t - 4.50) / 0.50)) * cfg.s(12)))
                y2 = cfg.s(414) + sl
                h2 = cfg.s(92)
                draw.rounded_rectangle(
                    [left_x, y2, left_x + max_card_w, y2 + h2],
                    radius=cfg.s(14),
                    fill=(*PANEL_RGB, int(235 * l2_op)),
                    outline=(*BORDER_RGB, int(220 * l2_op)),
                    width=max(1, cfg.s(1.5)),
                )
                draw.rounded_rectangle(
                    [left_x + cfg.s(10), y2 + cfg.s(16), left_x + cfg.s(15), y2 + h2 - cfg.s(16)],
                    radius=cfg.s(3),
                    fill=(*GREEN_RGB, int(245 * l2_op)),
                )
                draw_text_centered_y(
                    draw, left_x + cfg.s(38), y2 + h2 // 2,
                    lines[1], font_line, (*WHITE_RGB, int(250 * l2_op)),
                )

            # Line 3: honest limitation callout
            l3_op = fade_envelope(t, 8.20, fade_in=0.55)
            if l3_op > 0.005:
                sl = int(round((1.0 - ease_out_cubic((t - 8.20) / 0.55)) * cfg.s(12)))
                y3 = cfg.s(534) + sl
                h3 = cfg.s(108)
                draw.rounded_rectangle(
                    [left_x, y3, left_x + max_card_w, y3 + h3],
                    radius=cfg.s(14),
                    fill=(24, 21, 18, int(230 * l3_op)),
                    outline=(*AMBER_RGB, int(175 * l3_op)),
                    width=max(1, cfg.s(1.5)),
                )
                draw.rounded_rectangle(
                    [left_x + cfg.s(10), y3 + cfg.s(16), left_x + cfg.s(15), y3 + h3 - cfg.s(16)],
                    radius=cfg.s(3),
                    fill=(*AMBER_RGB, int(235 * l3_op)),
                )
                wrapped = wrap_text(draw, lines[2], font_caveat, max_card_w - cfg.s(76))
                if len(wrapped) == 1:
                    draw_text_centered_y(
                        draw, left_x + cfg.s(38), y3 + h3 // 2,
                        wrapped[0], font_caveat, (*WHITE_RGB, int(238 * l3_op)),
                    )
                else:
                    lh = text_size(draw, wrapped[0], font_caveat)[1]
                    gap = cfg.s(8)
                    tot_h = lh * len(wrapped) + gap * (len(wrapped) - 1)
                    cy = y3 + (h3 - tot_h) // 2 + lh // 2
                    for ln in wrapped:
                        draw_text_centered_y(
                            draw, left_x + cfg.s(38), cy, ln, font_caveat,
                            (*WHITE_RGB, int(238 * l3_op)),
                        )
                        cy += lh + gap

            # Final big line: "AI warns. Hardware decides."
            f_op = fade_envelope(t, 12.40, fade_in=0.70)
            if f_op > 0.005:
                sl = int(round((1.0 - ease_out_cubic((t - 12.40) / 0.70)) * cfg.s(14)))
                cy = cfg.s(815) + sl
                part_a = "AI warns. "
                part_b = "Hardware decides."
                if final_line == part_a + part_b:
                    wa, _ = text_size(draw, part_a, font_final)
                    wb, _ = text_size(draw, part_b, font_final)
                    sx = (cfg.width - (wa + wb)) // 2
                    draw_text_centered_y(draw, sx, cy, part_a, font_final, (*MUTED_RGB, int(245 * f_op)))
                    draw_text_centered_y(draw, sx + wa, cy, part_b, font_final, (*WHITE_RGB, int(255 * f_op)))
                else:
                    draw_text_centered(
                        draw, cfg.width // 2, cy, final_line, font_final,
                        (*WHITE_RGB, int(255 * f_op)),
                    )

            composite_rgba(frame, ov, 1.0)
            yield frame

    pipe_rgb_frames_to_mp4(cfg, out_path, num_frames, frames(), desc="scene 12 sofie_card")


def render_scene_13_end_card(
    cfg: RenderConfig, scene: dict, out_path: Path, num_frames: int
) -> None:
    """Scene 13: Clean dark end card with repo, mono commands, lab link, gentle fade out."""
    bg = make_dark_grid_bg(cfg, glow_center=(0.5, 0.44), glow_rgb=CYAN_RGB, glow_strength=0.08)
    repo_txt: str = scene["repo"]
    commands: list[str] = scene["commands"]
    lab_txt: str = scene["lab"]

    font_repo = FONTS.get("bold", cfg.s(54))
    font_cmd = FONTS.get("mono_bold", cfg.s(30))
    font_lab = FONTS.get("regular", cfg.s(30))

    dummy_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    max_cmd_w = max((text_size(dummy_draw, c, font_cmd)[0] for c in commands), default=0)
    cmd_box_w = max(cfg.s(760), max_cmd_w + cfg.s(96))
    cmd_box_h = cfg.s(78)
    cx = cfg.width // 2

    def frames() -> Iterator[Image.Image]:
        for i in range(num_frames):
            t = i / cfg.fps
            frame = bg.copy()
            ov = Image.new("RGBA", (cfg.width, cfg.height), (0, 0, 0, 0))
            draw = ImageDraw.Draw(ov, "RGBA")

            # Repo URL
            op0 = fade_envelope(t, 0.35, fade_in=0.55)
            if op0 > 0.005:
                draw_text_centered(
                    draw, cx, cfg.s(305), repo_txt, font_repo, (*WHITE_RGB, int(255 * op0))
                )
                bar_w = cfg.s(140)
                draw.rounded_rectangle(
                    [cx - bar_w // 2, cfg.s(358), cx + bar_w // 2, cfg.s(363)],
                    radius=cfg.s(3),
                    fill=(*CYAN_RGB, int(235 * op0)),
                )

            # Mono command lines
            for idx, cmd_line in enumerate(commands):
                t_start = 1.35 + idx * 0.90
                op = fade_envelope(t, t_start, fade_in=0.50)
                if op <= 0.005:
                    continue
                sl = int(round((1.0 - ease_out_cubic((t - t_start) / 0.50)) * cfg.s(10)))
                x1 = cx - cmd_box_w // 2
                y1 = cfg.s(430) + idx * cfg.s(104) + sl
                x2 = x1 + cmd_box_w
                y2 = y1 + cmd_box_h
                acc = GREEN_RGB if idx == 0 else CYAN_RGB

                draw.rounded_rectangle(
                    [x1, y1, x2, y2],
                    radius=cfg.s(12),
                    fill=(*PANEL_RGB, int(238 * op)),
                    outline=(*BORDER_RGB, int(225 * op)),
                    width=max(1, cfg.s(1.5)),
                )
                draw.rounded_rectangle(
                    [x1 + cfg.s(10), y1 + cfg.s(14), x1 + cfg.s(14), y2 - cfg.s(14)],
                    radius=cfg.s(2),
                    fill=(*acc, int(245 * op)),
                )
                # Highlight command prefix before "("
                paren_idx = cmd_line.find("(")
                if paren_idx > 0:
                    left_part = cmd_line[:paren_idx]
                    right_part = cmd_line[paren_idx:]
                    lw, _ = text_size(draw, left_part, font_cmd)
                    draw_text_centered_y(
                        draw, x1 + cfg.s(40), y1 + cmd_box_h // 2,
                        left_part, font_cmd, (*acc, int(255 * op)),
                    )
                    draw_text_centered_y(
                        draw, x1 + cfg.s(40) + lw, y1 + cmd_box_h // 2,
                        right_part, font_cmd, (*MUTED_RGB, int(240 * op)),
                    )
                else:
                    draw_text_centered_y(
                        draw, x1 + cfg.s(40), y1 + cmd_box_h // 2,
                        cmd_line, font_cmd, (*WHITE_RGB, int(250 * op)),
                    )

            # Watchdog Lab link
            op_lab = fade_envelope(t, 3.30, fade_in=0.60)
            if op_lab > 0.005:
                prefix = "Watchdog Lab: "
                if lab_txt.startswith(prefix):
                    url_part = lab_txt[len(prefix):]
                    pw, _ = text_size(draw, prefix, font_lab)
                    uw, _ = text_size(draw, url_part, font_lab)
                    sx = cx - (pw + uw) // 2
                    cy = cfg.s(715)
                    draw_text_centered_y(draw, sx, cy, prefix, font_lab, (*MUTED_RGB, int(245 * op_lab)))
                    draw_text_centered_y(draw, sx + pw, cy, url_part, font_lab, (*CYAN_RGB, int(255 * op_lab)))
                else:
                    draw_text_centered(
                        draw, cx, cfg.s(715), lab_txt, font_lab, (*CYAN_RGB, int(255 * op_lab))
                    )

            composite_rgba(frame, ov, 1.0)
            yield frame

    # Gentle 1.0 s fade to black at the very end of the video
    pipe_rgb_frames_to_mp4(
        cfg, out_path, num_frames, frames(), desc="scene 13 end_card",
        fade_in=SCENE_FADE_SEC, fade_out=1.00,
    )


SCENE_RENDERERS: dict[str, Callable[[RenderConfig, dict, Path, int], None]] = {
    "hero_title": render_scene_01_hero,
    "clip_caption": render_scene_02_clip_caption,
    "tier1_crash": render_scene_03_tier1,
    "tier2_hang": render_scene_04_tier2,
    "tier3_stall": render_scene_05_tier3,
    "reboot_banner": render_scene_06_reboot_banner,
    "codelab_section": render_scene_07_codelab,
    "gif_pair": render_scene_08_gif_pair,
    "least_privilege": render_scene_09_least_privilege,
    "blackbox": render_scene_10_blackbox,
    "evidence_card": render_scene_11_evidence,
    "sofie_card": render_scene_12_sofie,
    "end_card": render_scene_13_end_card,
}


# ---------------------------------------------------------------------------
# Asset validation, concat, audio mux, and CLI entry point
# ---------------------------------------------------------------------------

def required_assets_for_scenes(scenes: list[dict], need_audio: bool) -> list[Path]:
    paths: list[Path] = []
    if need_audio:
        paths.append(AUDIO_PATH)
    asset_keys = (
        "video",
        "image",
        "banner_image",
        "img_mismatch",
        "img_diff",
        "gif_compare",
        "gif_first",
        "gif_second",
        "img_first",
        "img_second",
    )
    seen: set[Path] = set()
    for sc in scenes:
        for k in asset_keys:
            if k in sc:
                p = REPO_ROOT / sc[k]
                if p not in seen:
                    seen.add(p)
                    paths.append(p)
    return paths


def concat_and_mux(
    cfg: RenderConfig,
    segment_paths: list[Path],
    audio_path: Path,
    output_path: Path,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    concat_txt = cfg.tmp_dir / "concat.txt"
    concat_video = cfg.tmp_dir / "concat_video.mp4"

    lines = []
    for seg in segment_paths:
        escaped = seg.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"[concat] Joining {len(segment_paths)} segments ...")
    run_ffmpeg(
        [
            cfg.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_txt),
            "-c:v", "copy",
            "-an",
            str(concat_video),
        ],
        desc="concat segments",
    )

    print(f"[mux] Muxing audio ({audio_path.name}) -> {output_path} ...")
    run_ffmpeg(
        [
            cfg.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", str(concat_video),
            "-i", str(audio_path),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-shortest",
            "-movflags", "+faststart",
            str(output_path),
        ],
        desc="mux final video and audio",
    )


def mux_single_scene_audio(
    cfg: RenderConfig,
    scene: dict,
    video_path: Path,
    out_with_audio: Path,
) -> None:
    """Mux the matching voiceover slice onto a single --only scene for quick sync checks."""
    _, _, num_frames, dur = scene_frame_span(scene, cfg.fps)
    _ = num_frames
    run_ffmpeg(
        [
            cfg.ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", str(video_path),
            "-ss", f"{scene['start']:.4f}",
            "-t", f"{dur:.4f}",
            "-i", str(AUDIO_PATH),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-shortest",
            "-movflags", "+faststart",
            str(out_with_audio),
        ],
        desc=f"mux audio slice for scene {scene['id']:02d}",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render the TETHER hackathon demo video."
    )
    parser.add_argument(
        "--only",
        type=int,
        default=None,
        metavar="N",
        help="Render only scene N (1-based index) for quick checks.",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Render at 960x540 with faster encoding for quick iteration.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Override output MP4 path.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Reuse already-rendered scene MP4s in tmp/ when present.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    width, height = (960, 540) if args.preview else (1920, 1080)
    tmp_dir = (TMP_ROOT / "preview") if args.preview else TMP_ROOT
    tmp_dir.mkdir(parents=True, exist_ok=True)

    output_path = (
        args.output
        if args.output is not None
        else (PREVIEW_OUTPUT if args.preview else DEFAULT_OUTPUT)
    )

    if args.only is not None:
        selected = [sc for sc in SCENES if sc["id"] == args.only]
        if not selected:
            valid = ", ".join(str(sc["id"]) for sc in SCENES)
            print(f"[ERROR] --only {args.only} not found. Valid scene IDs: {valid}", file=sys.stderr)
            return 2
    else:
        selected = list(SCENES)

    # Validate timeline continuity on full render
    if args.only is None:
        for prev, nxt in zip(SCENES, SCENES[1:]):
            if abs(prev["end"] - nxt["start"]) > 1e-6:
                print(
                    f"[WARN] Gap/overlap between scene {prev['id']} end ({prev['end']}) "
                    f"and scene {nxt['id']} start ({nxt['start']})",
                    file=sys.stderr,
                )

    need_audio = args.only is None
    missing = [p for p in required_assets_for_scenes(selected, need_audio) if not p.is_file()]
    if missing:
        print("[ERROR] Missing required asset file(s):", file=sys.stderr)
        for p in missing:
            print(f"  - {p}", file=sys.stderr)
        return 1

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cfg = RenderConfig(
        ffmpeg=ffmpeg_exe,
        width=width,
        height=height,
        fps=FPS,
        preview=args.preview,
        tmp_dir=tmp_dir,
        skip_existing=args.skip_existing,
    )

    mode_str = "PREVIEW 960x540" if cfg.preview else "FULL 1920x1080"
    print(f"TETHER submission video renderer ({mode_str}, {FPS} fps)")
    print(f"  repo root : {REPO_ROOT}")
    print(f"  ffmpeg    : {ffmpeg_exe}")
    print(f"  tmp dir   : {tmp_dir}")

    t_all = time.perf_counter()
    segment_paths: list[Path] = []

    for idx, sc in enumerate(selected, start=1):
        _, _, num_frames, dur = scene_frame_span(sc, cfg.fps)
        seg_path = tmp_dir / f"scene_{sc['id']:02d}.mp4"
        segment_paths.append(seg_path)

        if cfg.skip_existing and seg_path.is_file() and seg_path.stat().st_size > 0:
            print(
                f"[{idx:02d}/{len(selected):02d}] Scene {sc['id']:02d} "
                f"({sc['start']:.1f}s–{sc['end']:.1f}s, {dur:.2f}s / {num_frames}f): "
                f"SKIPPED (exists)"
            )
            continue

        print(
            f"[{idx:02d}/{len(selected):02d}] Scene {sc['id']:02d} "
            f"({sc['start']:.1f}s–{sc['end']:.1f}s, {dur:.2f}s / {num_frames}f): "
            f"{sc['label']} ..."
        )
        t0 = time.perf_counter()
        renderer = SCENE_RENDERERS[sc["kind"]]
        renderer(cfg, sc, seg_path, num_frames)
        dt = time.perf_counter() - t0
        print(f"         done in {dt:.1f}s -> {seg_path.name}")

    if args.only is not None:
        sc = selected[0]
        seg_path = segment_paths[0]
        if AUDIO_PATH.is_file():
            audio_check = tmp_dir / f"scene_{sc['id']:02d}_with_audio.mp4"
            mux_single_scene_audio(cfg, sc, seg_path, audio_check)
            print(f"Single-scene check with audio: {audio_check}")
        else:
            print(f"Single-scene video: {seg_path}")
        return 0

    concat_and_mux(cfg, segment_paths, AUDIO_PATH, output_path)
    total_dt = time.perf_counter() - t_all
    total_frames = sum(scene_frame_span(sc, cfg.fps)[2] for sc in SCENES)
    print(
        f"Done in {total_dt:.1f}s! Output: {output_path} "
        f"({total_frames} frames, {total_frames / cfg.fps:.2f} s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
