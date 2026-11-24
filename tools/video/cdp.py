#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Minimal stdlib-only RFC 6455 WebSocket + Chrome DevTools Protocol (CDP) screencast client.

Launches headless Chrome or Edge with a fresh temporary --user-data-dir (deleted on exit),
attaches to the page target via DevToolsActivePort + /json, overrides the viewport via
Emulation.setDeviceMetricsOverride, navigates to the dashboard URL, and streams JPEG frames
directly to disk using Page.startScreencast + Page.screencastFrameAck.

CDP documentation references (https://chromedevtools.github.io/devtools-protocol/tot/):
  - Page.enable, Page.navigate, Page.loadEventFired
  - Page.startScreencast, Page.screencastFrame, Page.screencastFrameAck, Page.stopScreencast
  - Page.captureScreenshot (initial & final boundary snapshots)
  - Emulation.setDeviceMetricsOverride
  - Browser.close
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import urllib.request

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
clock_ns = time.perf_counter_ns


class WebSocketError(RuntimeError):
    """Protocol or handshake error in the minimal RFC 6455 WebSocket client."""


def compute_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def mask_payload(data: bytes, mask: bytes) -> bytes:
    """XOR `data` with 4-byte `mask` per RFC 6455 section 5.3."""
    n = len(data)
    if n == 0:
        return b""
    rep = (mask * ((n // 4) + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")


class WebSocketClient:
    """Minimal RFC 6455 client supporting text/binary frames, 16/64-bit lengths,
    client masking, message fragmentation reassembly, ping/pong, and close.
    """

    def __init__(self, sock: socket.socket, initial_rx: bytes = b"") -> None:
        self._sock = sock
        self._rx_buf = bytearray(initial_rx)
        self._send_lock = threading.Lock()
        self._closed = False
        self._close_sent = False

    @classmethod
    def connect(cls, ws_url: str, timeout: float = 10.0) -> WebSocketClient:
        parsed = urlsplit(ws_url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"only ws:// URLs are supported, got {ws_url!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        sock = socket.create_connection((host, port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = compute_accept_key(sec_key)
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {sec_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            ).encode("ascii")
            sock.sendall(req)

            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise WebSocketError("EOF during WebSocket HTTP upgrade handshake")
                buf.extend(chunk)
                if len(buf) > 65536:
                    raise WebSocketError("WebSocket HTTP upgrade response headers too large")

            hdr_end = buf.index(b"\r\n\r\n")
            raw_hdr = bytes(buf[:hdr_end]).decode("latin-1")
            leftover = bytes(buf[hdr_end + 4 :])

            lines = raw_hdr.split("\r\n")
            status_line = lines[0] if lines else ""
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                raise WebSocketError(f"WebSocket upgrade rejected: {status_line!r}")

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() != "websocket":
                raise WebSocketError(f"missing/invalid Upgrade header: {headers!r}")
            got_accept = headers.get("sec-websocket-accept", "")
            if got_accept != expected_accept:
                raise WebSocketError(
                    f"invalid Sec-WebSocket-Accept: got {got_accept!r}, expected {expected_accept!r}"
                )

            return cls(sock, leftover)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def settimeout(self, timeout: float | None) -> None:
        self._sock.settimeout(timeout)

    def _read_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise WebSocketError("unexpected EOF on WebSocket stream")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        n = len(payload)
        first = 0x80 | (opcode & 0x0F)
        mask = os.urandom(4)
        if n < 126:
            header = struct.pack("!BB", first, 0x80 | n)
        elif n <= 0xFFFF:
            header = struct.pack("!BBH", first, 0x80 | 126, n)
        else:
            header = struct.pack("!BBQ", first, 0x80 | 127, n)
        masked_data = mask_payload(payload, mask)
        with self._send_lock:
            self._sock.sendall(header + mask + masked_data)

    def send_text(self, text: str) -> None:
        if self._closed:
            raise WebSocketError("cannot send on closed WebSocket")
        self._send_frame(0x1, text.encode("utf-8"))

    def send_ping(self, payload: bytes = b"") -> None:
        if len(payload) > 125:
            raise ValueError("Ping payload must be <= 125 bytes")
        self._send_frame(0x9, payload)

    def send_pong(self, payload: bytes = b"") -> None:
        if len(payload) > 125:
            payload = payload[:125]
        self._send_frame(0xA, payload)

    def _read_one_frame(self) -> tuple[bool, int, bytes]:
        b0, b1 = self._read_exact(2)
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        is_masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        mask_key = self._read_exact(4) if is_masked else b""
        payload = self._read_exact(length)
        if is_masked:
            payload = mask_payload(payload, mask_key)
        return fin, opcode, payload

    def recv_message(self, timeout: float | None = None) -> str | bytes | None:
        """Read the next complete data message (reassembling fragments and answering Pings).

        Returns None when a Close frame is received.
        """
        if self._closed:
            return None

        frag_opcode: int | None = None
        frag_chunks: list[bytes] = []

        while True:
            if not self._rx_buf and frag_opcode is None:
                self._sock.settimeout(timeout)
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise WebSocketError("unexpected EOF on WebSocket stream")
                self._rx_buf.extend(chunk)
            self._sock.settimeout(10.0 if timeout is not None else None)
            fin, opcode, payload = self._read_one_frame()

            if opcode == 0x9:  # Ping
                try:
                    self.send_pong(payload)
                except OSError:
                    pass
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                if not self._close_sent:
                    reply = payload[:2] if len(payload) >= 2 else struct.pack("!H", 1000)
                    try:
                        self._close_sent = True
                        self._send_frame(0x8, reply)
                    except OSError:
                        pass
                self._closed = True
                try:
                    self._sock.close()
                except OSError:
                    pass
                return None

            if opcode in (0x1, 0x2):
                if frag_opcode is not None:
                    raise WebSocketError("new data frame started before fragmented message finished")
                if fin:
                    return payload.decode("utf-8") if opcode == 0x1 else payload
                frag_opcode = opcode
                frag_chunks = [payload]
            elif opcode == 0x0:
                if frag_opcode is None:
                    raise WebSocketError("unexpected continuation frame (opcode 0)")
                frag_chunks.append(payload)
                if fin:
                    full = b"".join(frag_chunks)
                    op = frag_opcode
                    frag_opcode = None
                    frag_chunks = []
                    return full.decode("utf-8") if op == 0x1 else full
            else:
                raise WebSocketError(f"unsupported WebSocket opcode: 0x{opcode:x}")

    def send_close(self, code: int = 1000) -> None:
        """Send a masked Close frame without reading from the socket (safe when another thread reads)."""
        if self._closed or self._close_sent:
            return
        self._close_sent = True
        try:
            self._send_frame(0x8, struct.pack("!H", code))
        except OSError:
            pass

    def close(self, code: int = 1000) -> None:
        if self._closed:
            return
        if not self._close_sent:
            self._close_sent = True
            try:
                self._send_frame(0x8, struct.pack("!H", code))
                self._sock.settimeout(0.5)
                while not self._closed:
                    _, opcode, _ = self._read_one_frame()
                    if opcode == 0x8:
                        break
            except (OSError, WebSocketError):
                pass
        self._closed = True
        try:
            self._sock.close()
        except OSError:
            pass


def find_browser(explicit_path: str | None = None) -> str | None:
    """Locate Chrome or Edge executable (explicit path -> Windows standard dirs -> PATH)."""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return str(p)
        resolved = shutil.which(explicit_path)
        if resolved:
            return resolved
        return None

    if os.name == "nt":
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pfx86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")

        # Chrome first, then Edge.
        win_candidates = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pfx86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        if local:
            win_candidates.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
        for path_name in ("chrome", "chrome.exe"):
            w = shutil.which(path_name)
            if w:
                win_candidates.append(Path(w))

        win_candidates.extend(
            [
                Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            ]
        )
        if local:
            win_candidates.append(Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
        for path_name in ("msedge", "msedge.exe"):
            w = shutil.which(path_name)
            if w:
                win_candidates.append(Path(w))

        for cand in win_candidates:
            if cand.is_file():
                return str(cand)

    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "microsoft-edge-stable",
    ):
        found = shutil.which(name)
        if found:
            return found
    return None


def require_browser(explicit_path: str | None = None) -> str:
    found = find_browser(explicit_path)
    if found is None:
        if explicit_path:
            raise RuntimeError(f"Browser executable not found at --browser {explicit_path!r}.")
        raise RuntimeError(
            "No headless-capable Chromium browser (Chrome or Edge) found. "
            "Install Google Chrome / Chromium / Microsoft Edge or pass --browser PATH."
        )
    return found


class CdpSession:
    """Thin command/event multiplexer over a CDP page WebSocket."""

    def __init__(self, ws: WebSocketClient) -> None:
        self.ws = ws
        self._next_id = 1
        self._id_lock = threading.Lock()
        self._pending: dict[int, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._event_handlers: list[Any] = []
        self._closed = False
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._rx_thread.start()

    def on_event(self, callback: Any) -> None:
        with self._cond:
            self._event_handlers.append(callback)

    def _rx_loop(self) -> None:
        self.ws.settimeout(0.5)
        while not self._closed:
            try:
                raw = self.ws.recv_message(timeout=0.5)
            except TimeoutError:
                continue
            except (OSError, WebSocketError):
                break
            if raw is None:
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            recv_mono_ns = clock_ns()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            if "id" in msg:
                with self._cond:
                    self._pending[int(msg["id"])] = msg
                    self._cond.notify_all()
            elif "method" in msg:
                with self._cond:
                    handlers = list(self._event_handlers)
                for cb in handlers:
                    try:
                        cb(msg["method"], msg.get("params") or {}, recv_mono_ns)
                    except Exception:
                        pass

        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        with self._id_lock:
            cmd_id = self._next_id
            self._next_id += 1
        payload = json.dumps({"id": cmd_id, "method": method, "params": params or {}})
        self.ws.send_text(payload)

        deadline = time.perf_counter() + timeout
        with self._cond:
            while cmd_id not in self._pending and not self._closed:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    raise TimeoutError(f"CDP command {method} timed out after {timeout}s")
                self._cond.wait(timeout=rem)
            if cmd_id not in self._pending:
                raise WebSocketError(f"CDP connection closed while waiting for {method}")
            resp = self._pending.pop(cmd_id)

        if "error" in resp:
            raise RuntimeError(f"CDP error in {method}: {resp['error']}")
        return resp.get("result") or {}

    def send_nowait(self, method: str, params: dict[str, Any] | None = None) -> None:
        with self._id_lock:
            cmd_id = self._next_id
            self._next_id += 1
        payload = json.dumps({"id": cmd_id, "method": method, "params": params or {}})
        try:
            self.ws.send_text(payload)
        except (OSError, WebSocketError):
            pass

    def close(self) -> None:
        self._closed = True
        self.ws.send_close()
        self._rx_thread.join(timeout=1.0)
        self.ws._closed = True
        try:
            self.ws._sock.close()
        except OSError:
            pass
        self._rx_thread.join(timeout=0.5)


class HeadlessScreencast:
    """Headless Chrome/Edge viewport capture streaming JPEG frames + index.jsonl to disk."""

    def __init__(
        self,
        browser_bin: str,
        width: int,
        height: int,
        name: str = "capture",
    ) -> None:
        self.browser_bin = browser_bin
        self.width = int(width)
        self.height = int(height)
        self.name = name

        self.profile_dir: Path | None = None
        self.proc: subprocess.Popen[Any] | None = None
        self.cdp_port: int | None = None
        self.browser_version: str = "unknown"
        self.session: CdpSession | None = None

        self.frames_dir: Path | None = None
        self.index_path: Path | None = None
        self._index_fp: Any = None
        self._frame_lock = threading.Lock()
        self._capturing = False
        self._load_event = threading.Event()
        self.frame_paths: list[Path] = []
        self.frame_timestamps_ns: list[int] = []

    def launch(self, startup_timeout_s: float = 20.0) -> None:
        """Launch headless browser on about:blank with a fresh profile and set viewport metrics."""
        self.profile_dir = Path(tempfile.mkdtemp(prefix=f"tether_cdp_{self.name}_"))
        cmd = [
            self.browser_bin,
            "--headless=new",
            f"--user-data-dir={self.profile_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--hide-scrollbars",
            "--mute-audio",
            "--force-device-scale-factor=1",
            f"--window-size={self.width},{self.height}",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        port_file = self.profile_dir / "DevToolsActivePort"
        deadline = time.perf_counter() + startup_timeout_s
        port: int | None = None
        while time.perf_counter() < deadline:
            if self.proc.poll() is not None:
                err_txt = ""
                if self.proc.stderr is not None:
                    err_txt = self.proc.stderr.read().decode("utf-8", errors="replace")
                raise RuntimeError(
                    f"Browser exited early (rc={self.proc.returncode}): {err_txt.strip()}"
                )
            if port_file.is_file():
                try:
                    lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines and lines[0].strip().isdigit():
                        cand = int(lines[0].strip())
                        if cand > 0:
                            port = cand
                            break
                except OSError:
                    pass
            time.sleep(0.05)

        if port is None:
            self.close()
            raise RuntimeError(f"Timed out waiting for DevToolsActivePort in {self.profile_dir}")
        self.cdp_port = port

        # Query /json/version and wait for a page target in /json.
        ws_url: str | None = None
        while time.perf_counter() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/version", timeout=1.0
                ) as rv:
                    ver_info = json.loads(rv.read().decode("utf-8"))
                    self.browser_version = str(ver_info.get("Browser", "unknown"))
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json", timeout=1.0
                ) as rl:
                    targets = json.loads(rl.read().decode("utf-8"))
                for tgt in targets:
                    if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                        ws_url = str(tgt["webSocketDebuggerUrl"])
                        break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.05)

        if not ws_url:
            self.close()
            raise RuntimeError(f"No debuggable page target found on CDP port {port}")

        ws = WebSocketClient.connect(ws_url, timeout=10.0)
        self.session = CdpSession(ws)
        self.session.on_event(self._on_cdp_event)
        self.session.call("Page.enable")
        self.session.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": self.width,
                "height": self.height,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )

    def _write_jpeg_frame(self, jpg_bytes: bytes, t_mono_ns: int) -> None:
        with self._frame_lock:
            if not self._capturing or self.frames_dir is None or self._index_fp is None:
                return
            if self.frame_timestamps_ns and t_mono_ns < self.frame_timestamps_ns[-1]:
                t_mono_ns = self.frame_timestamps_ns[-1]
            idx = len(self.frame_paths)
            fname = f"frame_{idx:06d}.jpg"
            fpath = self.frames_dir / fname
            fpath.write_bytes(jpg_bytes)
            self.frame_paths.append(fpath)
            self.frame_timestamps_ns.append(t_mono_ns)
            rec = {
                "index": idx,
                "file": fname,
                "t_mono_ns": t_mono_ns,
                "bytes": len(jpg_bytes),
            }
            self._index_fp.write(json.dumps(rec, separators=(",", ":")) + "\n")
            if idx % 30 == 0:
                self._index_fp.flush()

    def _on_cdp_event(self, method: str, params: dict[str, Any], recv_mono_ns: int) -> None:
        if method == "Page.loadEventFired":
            self._load_event.set()
            return
        if method == "Page.screencastFrame" and self.session is not None:
            session_id = params.get("sessionId")
            if session_id is not None:
                self.session.send_nowait("Page.screencastFrameAck", {"sessionId": session_id})
            b64_data = params.get("data")
            if b64_data and self._capturing:
                try:
                    jpg_bytes = base64.b64decode(b64_data)
                except Exception:
                    return
                self._write_jpeg_frame(jpg_bytes, recv_mono_ns)

    def _capture_single_screenshot(self) -> None:
        if self.session is None:
            return
        try:
            res = self.session.call(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 90},
                timeout=5.0,
            )
            t_ns = clock_ns()
            b64_data = res.get("data")
            if b64_data:
                self._write_jpeg_frame(base64.b64decode(b64_data), t_ns)
        except Exception:
            pass

    def start_capture(self, url: str, frames_dir: Path, quality: int = 90) -> None:
        """Navigate to `url`, wait for initial load, and start Page.startScreencast."""
        if self.session is None:
            raise RuntimeError("Browser not launched; call launch() first")
        self.frames_dir = Path(frames_dir)
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.frames_dir / "index.jsonl"
        self._index_fp = open(self.index_path, "w", encoding="utf-8")

        self._load_event.clear()
        self.session.call("Page.navigate", {"url": url}, timeout=10.0)
        self._load_event.wait(timeout=3.0)

        with self._frame_lock:
            self._capturing = True

        # Anchor t_start immediately after load so initial calm windows have frame 0 ready.
        self._capture_single_screenshot()
        self.session.call(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": int(quality),
                "maxWidth": self.width,
                "maxHeight": self.height,
                "everyNthFrame": 1,
            },
            timeout=5.0,
        )

    def stop_capture(self) -> None:
        """Stop screencast, take a final boundary frame at stop instant, and flush index."""
        if self.session is not None and self._capturing:
            try:
                self.session.call("Page.stopScreencast", {}, timeout=2.0)
            except Exception:
                pass
            self._capture_single_screenshot()

        with self._frame_lock:
            self._capturing = False
            if self._index_fp is not None:
                try:
                    self._index_fp.flush()
                    self._index_fp.close()
                except OSError:
                    pass
                self._index_fp = None

    def close(self) -> None:
        """Stop capture, close browser + child processes cleanly, and delete temp profile."""
        try:
            self.stop_capture()
        except Exception:
            pass

        if self.session is not None:
            try:
                self.session.call("Browser.close", {}, timeout=1.5)
            except Exception:
                pass
            try:
                self.session.close()
            except Exception:
                pass
            self.session = None

        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                        )
                    else:
                        self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=2.0)
            if self.proc.stderr is not None:
                try:
                    self.proc.stderr.close()
                except OSError:
                    pass
            self.proc = None

        if self.profile_dir is not None:
            for _ in range(5):
                shutil.rmtree(self.profile_dir, ignore_errors=True)
                if not self.profile_dir.exists():
                    break
                time.sleep(0.05)
            self.profile_dir = None
