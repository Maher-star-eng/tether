# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Tests for qmp_watch against a fake QMP server over TCP (stdlib only).

Run: python3 -m unittest discover -s host/qmp -p "test_*.py"
"""
from __future__ import annotations

import io
import json
import socket
import threading
import unittest

import qmp_watch

GREETING = {"QMP": {"version": {"qemu": {"major": 8, "minor": 2, "micro": 2}}, "capabilities": []}}


def fake_qmp_server(events: list[dict], ready: threading.Event, port_box: list[int],
                    got_caps: list[bool], close_after: bool = True) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port_box.append(srv.getsockname()[1])
    ready.set()
    conn, _ = srv.accept()
    f = conn.makefile("rb")
    conn.sendall((json.dumps(GREETING) + "\r\n").encode())
    cmd = json.loads(f.readline())
    got_caps.append(cmd == {"execute": "qmp_capabilities"})
    conn.sendall(b'{"return": {}}\r\n')
    for ev in events:
        conn.sendall((json.dumps(ev) + "\r\n").encode())
    if not close_after:
        threading.Event().wait(3.0)
    f.close()
    conn.close()
    srv.close()


def start(events: list[dict], close_after: bool = True) -> tuple[str, list[bool], threading.Thread]:
    ready, port_box, got_caps = threading.Event(), [], []
    t = threading.Thread(target=fake_qmp_server,
                         args=(events, ready, port_box, got_caps, close_after), daemon=True)
    t.start()
    ready.wait(5)
    return f"tcp:127.0.0.1:{port_box[0]}", got_caps, t


WATCHDOG = {"event": "WATCHDOG", "data": {"action": "reset"},
            "timestamp": {"seconds": 1764000000, "microseconds": 250000}}
RESET = {"event": "RESET", "data": {"guest": True, "reason": "guest-reset"},
         "timestamp": {"seconds": 1764000000, "microseconds": 251000}}


class QmpWatchTest(unittest.TestCase):
    def test_logs_watchdog_then_reset_and_stops(self) -> None:
        addr, got_caps, t = start([{"event": "STOP"}, WATCHDOG, RESET, {"event": "RESUME"}])
        out = io.StringIO()
        rc = qmp_watch.watch(addr, until="RESET", timeout=5, out=out, log=None)
        t.join(5)
        self.assertEqual(rc, 0)
        self.assertEqual(got_caps, [True])
        recs = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["event"] for r in recs], ["STOP", "WATCHDOG", "RESET"])
        wd = recs[1]
        self.assertEqual(wd["src"], "qmp")
        self.assertEqual(wd["tier"], 3)
        self.assertEqual(wd["data"], {"action": "reset"})
        self.assertAlmostEqual(wd["qemu_ts"], 1764000000.25)
        self.assertIsInstance(wd["t_mono_ns"], int)
        self.assertLessEqual(recs[1]["t_mono_ns"], recs[2]["t_mono_ns"])

    def test_timeout_when_event_never_comes(self) -> None:
        addr, _, t = start([{"event": "STOP"}], close_after=False)
        rc = qmp_watch.watch(addr, until="WATCHDOG", timeout=1.0, out=io.StringIO(), log=None)
        t.join(5)
        self.assertEqual(rc, 1)

    def test_bad_address(self) -> None:
        with self.assertRaises(ValueError):
            qmp_watch.connect("serial:/dev/ttyS0", timeout=1)


if __name__ == "__main__":
    unittest.main()
