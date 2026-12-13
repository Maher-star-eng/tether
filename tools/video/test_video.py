# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Unit and end-to-end tests for tools/video (cdp.py, render_drone.py, record_demo.py).

Run: python3 -m unittest discover -s tools/video -p "test_*.py" -v
"""
from __future__ import annotations

import ctypes
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cdp  # noqa: E402
import record_demo  # noqa: E402
import replay_run  # noqa: E402
import render_drone  # noqa: E402

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]


def _srv_read_exact(conn: socket.socket, rx: bytearray, n: int) -> bytes:
    while len(rx) < n:
        chunk = conn.recv(max(4096, n - len(rx)))
        if not chunk:
            raise EOFError("client closed socket")
        rx.extend(chunk)
    out = bytes(rx[:n])
    del rx[:n]
    return out


def _srv_read_client_frame(conn: socket.socket, rx: bytearray) -> tuple[bool, int, bool, bytes]:
    b0, b1 = _srv_read_exact(conn, rx, 2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _srv_read_exact(conn, rx, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _srv_read_exact(conn, rx, 8))
    mask = _srv_read_exact(conn, rx, 4) if masked else b""
    payload = _srv_read_exact(conn, rx, length)
    if masked:
        payload = cdp.mask_payload(payload, mask)
    return fin, opcode, masked, payload


def _srv_send_frame(conn: socket.socket, fin: bool, opcode: int, payload: bytes) -> None:
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        hdr = struct.pack("!BB", b0, n)
    elif n <= 0xFFFF:
        hdr = struct.pack("!BBH", b0, 126, n)
    else:
        hdr = struct.pack("!BBQ", b0, 127, n)
    conn.sendall(hdr + payload)


def _pid_is_running(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        synchronize = 0x00100000
        wait_object_0 = 0x00000000
        handle = kernel32.OpenProcess(synchronize, 0, int(pid))
        if not handle:
            return False
        try:
            res = kernel32.WaitForSingleObject(handle, 0)
            return int(res) != wait_object_0
        finally:
            kernel32.CloseHandle(handle)
    else:
        import os

        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


def _decode_frame_count(ffmpeg_bin: str, mp4_path: Path) -> int:
    cp = subprocess.run(
        [ffmpeg_bin, "-v", "info", "-i", str(mp4_path), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if cp.returncode != 0:
        raise AssertionError(f"ffmpeg decode check failed for {mp4_path}:\n{cp.stderr}")
    matches = re.findall(r"frame=\s*(\d+)", cp.stderr)
    if not matches:
        raise AssertionError(f"could not parse frame= from ffmpeg stderr:\n{cp.stderr}")
    return int(matches[-1])


class TestVideoTools(unittest.TestCase):
    def test_1_rfc6455_websocket_handshake_lengths_fragmentation_ping_close(self) -> None:
        # 1a. Verify invalid Sec-WebSocket-Accept is rejected.
        bad_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        bad_srv.bind(("127.0.0.1", 0))
        bad_srv.listen(1)
        bad_port = bad_srv.getsockname()[1]

        def _bad_handshake_server() -> None:
            conn, _ = bad_srv.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n"
                    b"Sec-WebSocket-Accept: WRONG_ACCEPT_KEY\r\n\r\n"
                )
            finally:
                conn.close()
                bad_srv.close()

        t_bad = threading.Thread(target=_bad_handshake_server, daemon=True)
        t_bad.start()
        with self.assertRaises(cdp.WebSocketError):
            cdp.WebSocketClient.connect(f"ws://127.0.0.1:{bad_port}/devtools/page/1", timeout=3.0)
        t_bad.join(timeout=2.0)

        # 1b. Full server testing accept key, masked 10 B / 300 B / 70 KB frames,
        # fragmented server message with interleaved Ping->Pong, and Close handshake.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        server_results: dict[str, Any] = {"all_masked": True, "pong_payload": None, "close_seen": False}

        def _good_server() -> None:
            conn, _ = srv.accept()
            rx = bytearray()
            try:
                while b"\r\n\r\n" not in rx:
                    rx.extend(conn.recv(4096))
                hdr_end = rx.index(b"\r\n\r\n")
                req_txt = bytes(rx[:hdr_end]).decode("latin-1")
                del rx[: hdr_end + 4]

                sec_key = ""
                for line in req_txt.split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        sec_key = line.split(":", 1)[1].strip()
                accept = cdp.compute_accept_key(sec_key)
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )

                # Echo three text frames (10 B, 300 B, 70 KB).
                for _ in range(3):
                    fin, op, masked, payload = _srv_read_client_frame(conn, rx)
                    if not masked or not fin or op != 0x1:
                        server_results["all_masked"] = False
                    _srv_send_frame(conn, True, 0x1, payload)

                # Send a 3-fragment text message with a Ping frame interleaved mid-message.
                _srv_send_frame(conn, False, 0x1, b"frag-one|")
                _srv_send_frame(conn, True, 0x9, b"ping-token")
                _srv_send_frame(conn, False, 0x0, b"frag-two|")
                _srv_send_frame(conn, True, 0x0, b"frag-three")

                # Expect masked Pong from client.
                fin_p, op_p, masked_p, payload_p = _srv_read_client_frame(conn, rx)
                if fin_p and op_p == 0xA and masked_p:
                    server_results["pong_payload"] = payload_p

                # Expect Close from client and reply Close.
                _, op_c, masked_c, payload_c = _srv_read_client_frame(conn, rx)
                if op_c == 0x8 and masked_c:
                    server_results["close_seen"] = True
                    _srv_send_frame(conn, True, 0x8, payload_c[:2] or struct.pack("!H", 1000))
            finally:
                conn.close()
                srv.close()

        t_srv = threading.Thread(target=_good_server, daemon=True)
        t_srv.start()

        ws = cdp.WebSocketClient.connect(f"ws://127.0.0.1:{port}/devtools/page/ok", timeout=3.0)
        try:
            for msg in (
                "0123456789",               # 10 B (7-bit length)
                "M" * 300,                  # 300 B (16-bit extended length)
                "L" * (70 * 1024),          # 70 KB (64-bit extended length)
            ):
                ws.send_text(msg)
                echoed = ws.recv_message(timeout=3.0)
                self.assertEqual(echoed, msg)

            reassembled = ws.recv_message(timeout=3.0)
            self.assertEqual(reassembled, "frag-one|frag-two|frag-three")
        finally:
            ws.close()
            t_srv.join(timeout=3.0)

        self.assertTrue(server_results["all_masked"])
        self.assertEqual(server_results["pong_payload"], b"ping-token")
        self.assertTrue(server_results["close_seen"])

    def test_2_timeline_mapping_duplicates_drops_and_bounds(self) -> None:
        # FPS = 30 -> frame period ~33_333_333 ns; 4 frames at 0, 33.33ms, 66.67ms, 100ms
        # relative to t_start = 100_000_000 ns -> [100ms, 133.33ms, 166.67ms, 200ms].
        stamps_a = [
            80_000_000,   # index 0 (before t_start; superseded at 100ms by index 1 -> dropped)
            100_000_000,  # index 1 -> shown at t=100ms and duplicated at t=133.33ms (gap!)
            150_000_000,  # index 2 (superseded before 166.67ms by index 3 -> dropped)
            160_000_000,  # index 3 -> shown at t=166.67ms and duplicated at t=200ms
            250_000_000,  # index 4 (after t_end=210ms -> dropped)
        ]
        stamps_b = [
            100_000_000,  # later first frame -> sets t_start = 100_000_000
            130_000_000,
            165_000_000,
            210_000_000,  # earlier last frame -> sets t_end = 210_000_000
        ]

        t_start, t_end, frame_times = record_demo.compute_shared_timeline(
            stamps_a, stamps_b, fps=30
        )
        self.assertEqual(t_start, 100_000_000)
        self.assertEqual(t_end, 210_000_000)
        self.assertEqual(
            frame_times,
            [100_000_000, 133_333_333, 166_666_667, 200_000_000],
        )

        mapped_a = record_demo.map_capture_frames(stamps_a, frame_times)
        self.assertEqual(mapped_a["indices"], [1, 1, 3, 3])
        self.assertEqual(mapped_a["frames_received"], 5)
        self.assertEqual(mapped_a["unique_frames_used"], 2)
        self.assertEqual(mapped_a["duplicate_output_frames"], 2)
        self.assertEqual(mapped_a["dropped_frames"], 3)

        mapped_b = record_demo.map_capture_frames(stamps_b, frame_times)
        self.assertEqual(mapped_b["indices"], [0, 1, 2, 2])
        self.assertEqual(mapped_b["unique_frames_used"], 3)
        self.assertEqual(mapped_b["duplicate_output_frames"], 1)
        self.assertEqual(mapped_b["dropped_frames"], 1)

    def test_3_trajectory_nearest_sample_lookup(self) -> None:
        samples = [
            {"t_mono_ns": 1_000, "qpos": [0, 0, 0.1, 1, 0, 0, 0]},
            {"t_mono_ns": 5_000, "qpos": [0, 0, 0.5, 1, 0, 0, 0]},
            {"t_mono_ns": 9_000, "qpos": [0, 0, 0.9, 1, 0, 0, 0]},
        ]
        times = [s["t_mono_ns"] for s in samples]

        # Before first -> clamps to index 0
        self.assertEqual(render_drone.find_nearest_sample_index(times, 0), 0)
        self.assertEqual(render_drone.find_nearest_sample_index(times, 999), 0)
        # Interior nearest
        self.assertEqual(render_drone.find_nearest_sample_index(times, 2_900), 0)
        self.assertEqual(render_drone.find_nearest_sample_index(times, 3_100), 1)
        self.assertEqual(render_drone.find_nearest_sample_index(times, 5_000), 1)
        self.assertEqual(render_drone.find_nearest_sample_index(times, 7_500), 2)
        # After last -> clamps to last index
        self.assertEqual(render_drone.find_nearest_sample_index(times, 9_001), 2)
        self.assertEqual(render_drone.find_nearest_sample_index(times, 999_999), 2)
        self.assertEqual(
            render_drone.select_nearest_sample(samples, 7_500)["qpos"][2],
            0.9,
        )

    def test_4_mujoco_offscreen_renderer_ground_vs_air(self) -> None:
        if mujoco is None or np is None:
            raise unittest.SkipTest("mujoco/numpy not installed")
        try:
            frames = render_drone.render_states_rgb(
                [
                    [0.0, 0.0, 0.055, 1.0, 0.0, 0.0, 0.0],
                    [0.0, 0.0, 1.000, 1.0, 0.0, 0.0, 0.0],
                ],
                width=160,
                height=90,
            )
        except Exception as exc:
            raise unittest.SkipTest(f"mujoco.Renderer could not create GL context: {exc}") from exc

        gnd, air = frames
        self.assertEqual(gnd.shape, (90, 160, 3))
        self.assertEqual(air.shape, (90, 160, 3))
        self.assertEqual(gnd.dtype, np.uint8)

        # Neither frame is uniform, skybox makes top sky rows bright (not black),
        # and moving the drone from z=0.055 m to z=1.0 m changes pixels.
        self.assertGreater(float(np.std(gnd)), 1.0)
        self.assertGreater(float(np.std(air)), 1.0)
        self.assertGreater(float(np.mean(gnd[:10, :, :])), 140.0)
        diff = np.abs(gnd.astype(np.int16) - air.astype(np.int16))
        self.assertGreater(int(np.max(diff)), 10)
        self.assertGreater(float(np.mean(diff)), 0.1)

        # Verify "combined" camera preset also renders and differs from closer "wide" framing.
        comb_air = render_drone.render_states_rgb(
            [[0.0, 0.0, 1.000, 1.0, 0.0, 0.0, 0.0]],
            width=160,
            height=90,
            camera_preset="combined",
        )[0]
        preset_diff = np.abs(air.astype(np.int16) - comb_air.astype(np.int16))
        self.assertGreater(int(np.max(preset_diff)), 10)

    def test_5_ffmpeg_discovery_priority_order(self) -> None:
        # 1. $FFMPEG wins over PATH and imageio_ffmpeg.
        with (
            mock.patch.dict("os.environ", {"FFMPEG": "/env/custom-ffmpeg"}, clear=False),
            mock.patch.object(render_drone, "_isfile", side_effect=lambda p: p == "/env/custom-ffmpeg"),
            mock.patch.object(render_drone, "_which", return_value="/usr/bin/ffmpeg"),
            mock.patch.object(render_drone, "_imageio_ffmpeg_exe", return_value="/venv/imageio-ffmpeg"),
        ):
            self.assertEqual(render_drone.find_ffmpeg(), "/env/custom-ffmpeg")

        # 2. PATH wins over imageio_ffmpeg when $FFMPEG is unset.
        with (
            mock.patch.dict("os.environ", {"FFMPEG": ""}, clear=False),
            mock.patch.object(render_drone, "_which", side_effect=lambda c: "/usr/bin/ffmpeg" if c == "ffmpeg" else None),
            mock.patch.object(render_drone, "_imageio_ffmpeg_exe", return_value="/venv/imageio-ffmpeg"),
        ):
            self.assertEqual(render_drone.find_ffmpeg(), "/usr/bin/ffmpeg")

        # 3. imageio_ffmpeg fallback when $FFMPEG and PATH both miss.
        with (
            mock.patch.dict("os.environ", {"FFMPEG": ""}, clear=False),
            mock.patch.object(render_drone, "_which", return_value=None),
            mock.patch.object(render_drone, "_imageio_ffmpeg_exe", return_value="/venv/imageio-ffmpeg"),
        ):
            self.assertEqual(render_drone.find_ffmpeg(), "/venv/imageio-ffmpeg")

        # 4. None + clear RuntimeError when none of the three exist.
        with (
            mock.patch.dict("os.environ", {"FFMPEG": ""}, clear=False),
            mock.patch.object(render_drone, "_which", return_value=None),
            mock.patch.object(render_drone, "_imageio_ffmpeg_exe", return_value=None),
        ):
            self.assertIsNone(render_drone.find_ffmpeg())
            with self.assertRaises(RuntimeError):
                render_drone.require_ffmpeg()

    def test_replay_steps_window_and_reclocking(self) -> None:
        def ev(t, src, event, **kw):
            return {"t_mono_ns": t * replay_run.SEC, "src": src, "event": event, **kw}

        events = [ev(1, "flightctl", "START"), ev(10, "esc", "MODE", to="GUEST"),
                  ev(20, "flightctl", "FAULT_RX", fault=1), ev(30, "flightctl", "FAULT_RX", fault=2),
                  ev(40, "seu-inject", "STALL_BEGIN"), ev(41, "qmp", "WATCHDOG"),
                  ev(60, "kicker", "BOOT_CAUSE"), ev(70, "esc", "MODE", to="GUEST"),
                  ev(90, "sim", "STATS", label="x")]
        self.assertEqual([(n, r["t_mono_ns"] // replay_run.SEC) for n, _, r in replay_run.key_events(events)],
                         [(1, 10), (2, 20), (3, 30), (4, 40), (5, 41), (6, 60), (7, 70)])
        self.assertEqual([n for n, _, _ in replay_run.key_events(events[:3])], [1, 2])
        traj = [{"t_mono_ns": t * replay_run.SEC, "sim_time_ns": t * replay_run.SEC,
                 "qpos": [t, 0, 1, 1, 0, 0, 0]} for t in range(2, 100)]
        start, end = replay_run.window(events, traj)
        self.assertEqual((start, end), (6 * replay_run.SEC, 76 * replay_run.SEC))
        items = replay_run.timeline(events, traj, start, end)
        self.assertEqual([x[0] for x in items], sorted(x[0] for x in items))
        self.assertEqual((items[0][0], items[0][2]["event"]), (0, "START"))  # earlier events are not lost
        self.assertNotIn("STATS", [x[2].get("event") for x in items])  # after the window
        self.assertEqual(sum(x[1] == "traj" for x in items), 71)
        out = replay_run.relabel(events[-1], 5)
        self.assertEqual((out["t_mono_ns"], out["t_run_ns"], out["label"]), (5, 90 * replay_run.SEC, replay_run.LABEL))
        state = replay_run.state_of(traj[1], traj[0])
        self.assertEqual((state.pos, state.vel), ((3, 0, 1), (1.0, 0.0, 0.0)))

    def test_cli_needs_an_explicit_source(self) -> None:
        with self.assertRaises(SystemExit):
            record_demo.main([])

    def test_6_end_to_end_record_demo(self) -> None:
        if mujoco is None or np is None:
            raise unittest.SkipTest("mujoco/numpy not installed")
        ffmpeg_bin = render_drone.find_ffmpeg()
        browser_bin = cdp.find_browser()
        if ffmpeg_bin is None or browser_bin is None:
            raise unittest.SkipTest(
                f"end-to-end video test requires ffmpeg ({ffmpeg_bin}) and Chrome/Edge ({browser_bin})"
            )
        try:
            render_drone.render_states_rgb(
                [[0.0, 0.0, 0.055, 1.0, 0.0, 0.0, 0.0]],
                width=64,
                height=64,
            )
        except Exception as exc:
            raise unittest.SkipTest(f"mujoco.Renderer could not create GL context: {exc}") from exc

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            out_dir = Path(tmp) / "e2e_video"
            diag: dict[str, Any] = {}
            # 2s stall_at + 0.3s fake-wdt + ~3.9s safe-descent/hold + ~0.2s guest spawn = ~6.4s;
            # --seconds 8 ensures DISARMED -> GUEST -> SAFE -> LANDED (>= 3 mode changes)
            # completes reliably even under heavy CPU load while two headless browsers run.
            manifest = record_demo.record_demo(
                out_dir=out_dir,
                seconds=8.0,
                stall_at=2.0,
                stall_for=2.0,
                fake_wdt_ms=300.0,
                guest_delay=2.0,
                fps=30,
                port=0,
                browser_path=browser_bin,
                keep_frames=False,
                diagnostics_out=diag,
            )

            drone_mp4 = out_dir / "drone.mp4"
            dash_mp4 = out_dir / "dashboard.mp4"
            comb_mp4 = out_dir / "combined.mp4"
            manifest_json = out_dir / "manifest.json"
            for p in (drone_mp4, dash_mp4, comb_mp4, manifest_json):
                self.assertTrue(p.is_file(), f"missing output {p}")
                self.assertGreater(p.stat().st_size, 1024)

            # Manifest must contain only relative output paths (no absolute paths / usernames)
            # and must include unique_fps per capture.
            manifest_raw = manifest_json.read_text(encoding="utf-8")
            self.assertNotIn("_process_diagnostics", manifest)
            self.assertNotIn(str(out_dir), manifest_raw)
            for out_rel in manifest["outputs"].values():
                self.assertFalse(Path(out_rel).is_absolute(), f"expected relative path, got {out_rel}")
            self.assertGreater(manifest["captures"]["dash1920"]["unique_fps"], 0.0)
            self.assertGreater(manifest["captures"]["dash1280"]["unique_fps"], 0.0)

            self.assertFalse((out_dir / "frames_dash1920").exists())
            self.assertFalse((out_dir / "frames_dash1280").exists())

            n_drone = _decode_frame_count(ffmpeg_bin, drone_mp4)
            n_dash = _decode_frame_count(ffmpeg_bin, dash_mp4)
            n_comb = _decode_frame_count(ffmpeg_bin, comb_mp4)
            self.assertGreater(n_drone, 30)
            self.assertEqual(n_drone, manifest["frame_count"])
            self.assertEqual(n_dash, n_drone)
            self.assertEqual(n_comb, n_drone)

            self.assertGreaterEqual(len(manifest["mode_changes"]), 3)

            for key in ("sim_bridge", "dash1920_browser", "dash1280_browser"):
                pid = diag.get(key)
                self.assertFalse(_pid_is_running(pid), f"{key} (pid={pid}) still running after exit")

            for port_key in ("dashboard_port", "dash1920_cdp_port", "dash1280_cdp_port"):
                p_num = diag.get(port_key)
                if p_num:
                    with self.assertRaises(OSError):
                        with socket.create_connection(("127.0.0.1", int(p_num)), timeout=0.2):
                            pass

            print(
                f"  [video e2e] frames={n_drone} mode_changes={len(manifest['mode_changes'])} "
                f"browser={manifest['versions']['browser']}"
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
