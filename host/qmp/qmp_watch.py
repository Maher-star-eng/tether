#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Watch QEMU's QMP socket and log every event as one JSON line (CLAUDE.md section 5, item 1).

Each line: {"t_mono_ns", "src": "qmp", "event", "fault_id", "tier", "data", "qemu_ts"}.
WATCHDOG events are tagged tier 3 (plan B9). QEMU sends WATCHDOG *before* it acts
(docs/decisions.md QEMU-ACT-01), so this is the earliest host-side sign of a bite.

Kill test (a):  python3 host/qmp/qmp_watch.py --until RESET --timeout 60
"""
from __future__ import annotations

import argparse
import json
import select
import socket
import sys
import time
from typing import Any, TextIO

DEFAULT_ADDR = "unix:/tmp/tether-qmp.sock"


def connect(addr: str, timeout: float | None) -> socket.socket:
    """Open 'unix:/path' or 'tcp:host:port'."""
    kind, _, rest = addr.partition(":")
    if kind == "unix":
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("this Python has no AF_UNIX sockets; use tcp:host:port")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(rest)
        return sock
    if kind == "tcp":
        host, _, port = rest.rpartition(":")
        return socket.create_connection((host, int(port)), timeout=timeout)
    raise ValueError(f"address must be unix:/path or tcp:host:port, got {addr!r}")


class QmpClient:
    """Minimal QMP client: greeting, capability negotiation, then a stream of messages.

    Uses select() and its own line buffer. (A socket.makefile() reader is unusable after its
    first read timeout, which would kill the watcher during any quiet period.)
    """

    def __init__(self, sock: socket.socket) -> None:
        sock.settimeout(None)
        self._sock = sock
        self._buf = b""

    def read_message(self, timeout: float | None) -> dict[str, Any] | None:
        """Next message, or None if `timeout` seconds pass without a complete one."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self._buf:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([self._sock], [], [], wait)
            if not ready:
                return None
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ConnectionError("QMP connection closed")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        msg: dict[str, Any] = json.loads(line)
        return msg

    def handshake(self, timeout: float = 5.0) -> dict[str, Any]:
        greeting = self.read_message(timeout)
        if greeting is None or "QMP" not in greeting:
            raise ConnectionError(f"no valid QMP greeting: {greeting}")
        self._sock.sendall(b'{"execute": "qmp_capabilities"}\r\n')
        while True:
            msg = self.read_message(timeout)
            if msg is None:
                raise ConnectionError("no reply to qmp_capabilities")
            if "return" in msg:
                return greeting
            if "error" in msg:
                raise ConnectionError(f"qmp_capabilities failed: {msg['error']}")

    def close(self) -> None:
        self._sock.close()


def to_record(event: dict[str, Any], t_mono_ns: int) -> dict[str, Any]:
    name = event.get("event", "")
    ts = event.get("timestamp", {})
    qemu_ts = None
    if "seconds" in ts and "microseconds" in ts:
        qemu_ts = ts["seconds"] + ts["microseconds"] / 1e6
    return {
        "t_mono_ns": t_mono_ns,
        "src": "qmp",
        "event": name,
        "fault_id": None,
        "tier": 3 if name == "WATCHDOG" else None,
        "data": event.get("data", {}),
        "qemu_ts": qemu_ts,
    }


def watch(addr: str, until: str | None, timeout: float | None,
          out: TextIO, log: TextIO | None) -> int:
    """Return 0 when `until` is seen (or the connection closes with no `until`), 1 on timeout."""
    deadline = None if timeout is None else time.monotonic() + timeout
    client = QmpClient(connect(addr, timeout=5.0))
    try:
        client.handshake()
        while True:
            wait = None if deadline is None else deadline - time.monotonic()
            if wait is not None and wait <= 0:
                print(f"qmp_watch: timed out waiting for {until}", file=sys.stderr)
                return 1
            msg = client.read_message(wait)
            if msg is None or "event" not in msg:
                continue
            rec = to_record(msg, time.monotonic_ns())
            line = json.dumps(rec, separators=(",", ":"))
            print(line, file=out, flush=True)
            if log is not None:
                print(line, file=log, flush=True)
            if until is not None and rec["event"] == until:
                return 0
    except ConnectionError as exc:
        if until is None:
            return 0
        print(f"qmp_watch: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--addr", default=DEFAULT_ADDR, help=f"QMP address (default {DEFAULT_ADDR})")
    p.add_argument("--until", help="exit 0 once this event is seen, e.g. WATCHDOG or RESET")
    p.add_argument("--timeout", type=float, help="give up after this many seconds (exit 1)")
    p.add_argument("--log", help="also append JSON lines to this file")
    args = p.parse_args(argv)
    log = open(args.log, "a", encoding="utf-8") if args.log else None
    try:
        return watch(args.addr, args.until, args.timeout, sys.stdout, log)
    finally:
        if log is not None:
            log.close()


if __name__ == "__main__":
    sys.exit(main())
