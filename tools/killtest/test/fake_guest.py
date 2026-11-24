# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Test-only stand-in for shm-pingpong.c: same protocol, Python, on a host file.

Usage: python3 fake_guest.py SHM_FILE SECONDS
"""
from __future__ import annotations

import mmap
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "host" / "bridge"))
import abi  # noqa: E402


def main() -> int:
    path, seconds = sys.argv[1], float(sys.argv[2])
    with open(path, "r+b") as f:
        mm = mmap.mmap(f.fileno(), os.path.getsize(path))
    br = abi.Bridge(mm)
    last_seq = 0
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(0.0005)
        got = br.read_state()
        if got is not None:
            last_seq = got[1]
        br.write_cmd(abi.Cmd(guest_mono_ns=time.perf_counter_ns(), heartbeat=last_seq // 2))
    br.release()
    mm.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
