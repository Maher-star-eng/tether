# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Protocol test for kill test (b): host script + fake guest in two processes on one mapped file.

This checks the protocol and bookkeeping, not timing (it runs on the dev box, not in QEMU).
Run: python3 -m unittest discover -s tools/killtest -p "test_*.py"
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import shm_pingpong

HERE = Path(__file__).resolve().parent


class PingPongProtocol(unittest.TestCase):
    def test_host_and_fake_guest_exchange_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shm = Path(tmp) / "tether.shm"
            shm.write_bytes(bytes(4 * 1024 * 1024))
            # The host writes the header first; give the guest a moment before it starts.
            guest = subprocess.Popen([sys.executable, str(HERE / "test" / "fake_guest.py"),
                                      str(shm), "3.5"])
            try:
                s = shm_pingpong.run(str(shm), seconds=3.0, period_us=1000)
            finally:
                guest.wait(timeout=30)
        print("\n    " + str(s))
        self.assertGreater(s["frames_written"], 1000)
        self.assertGreater(s["guest_cmd_updates_seen"], 100)
        self.assertGreater(s["frames_echoed"], 100)
        self.assertIsNotNone(s["echo_ns_p50"])
        self.assertLess(s["echo_ns_p50"], 1_000_000_000)


if __name__ == "__main__":
    unittest.main()
