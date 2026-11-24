# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Check host/bridge/abi.py against include/tether_bridge.h, and the seqlock in both languages.

Needs a host C compiler ($CC, cc or gcc); the C-based tests are skipped without one.
Run: python3 -m unittest discover -s host/bridge -p "test_*.py"
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import abi

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CC = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
CFLAGS = ["-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{REPO / 'include'}"]


def build(tmp: Path, src: str, extra: list[str] | None = None) -> Path:
    exe = tmp / (Path(src).stem + (".exe" if os.name == "nt" else ""))
    subprocess.run([CC, *CFLAGS, *(extra or []), "-o", str(exe), str(HERE / "test" / src)],
                   check=True, capture_output=True, text=True)
    return exe


@unittest.skipIf(CC is None, "no host C compiler")
class AbiMatchesHeader(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory[str]
    tool: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.tool = build(Path(cls.tmp.name), "abi_tool.c")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def run_tool(self, *args: str) -> dict:
        out = subprocess.run([str(self.tool), *args], check=True, capture_output=True, text=True)
        return json.loads(out.stdout) if out.stdout.strip() else {}

    def test_layout(self) -> None:
        c = self.run_tool("layout")
        self.assertEqual(c["hdr_size"], abi.HDR_SIZE)
        self.assertEqual(c["state_size"], abi.STATE_SIZE)
        self.assertEqual(c["cmd_size"], abi.CMD_SIZE)
        self.assertEqual(c["sync_size"], abi.SYNC_SIZE)
        self.assertEqual(c["evring_size"], abi.EVRING_STRUCT_SIZE)
        self.assertEqual(c["shm_min"], abi.SHM_MIN)
        self.assertEqual(c["off"], {"hdr": abi.OFF_HDR, "state": abi.OFF_STATE, "cmd": abi.OFF_CMD,
                                    "sync": abi.OFF_SYNC, "evring": abi.OFF_EVRING})
        self.assertEqual(c["hdr"], abi.HDR_OFFSETS)
        self.assertEqual(c["state"], abi.STATE_OFFSETS)
        self.assertEqual(c["cmd"], abi.CMD_OFFSETS)
        self.assertEqual(c["sync"], abi.SYNC_OFFSETS)
        self.assertEqual(c["magic"], abi.MAGIC)
        self.assertEqual(c["version"], abi.ABI_VERSION)
        self.assertEqual(c["flag_safe_state_req"], abi.FLAG_SAFE_STATE_REQ)
        self.assertEqual(c["seq_read_tries"], abi.SEQ_READ_TRIES)

    def test_c_writes_python_reads(self) -> None:
        img = Path(self.tmp.name) / "c_wrote.bin"
        self.run_tool("write", str(img))
        buf = bytearray(img.read_bytes())
        br = abi.Bridge(buf)
        br.check_header()
        self.assertEqual(br.header()["flags"], abi.FLAG_SAFE_STATE_REQ)
        st_seq = br.read_state()
        cmd_seq = br.read_cmd()
        assert st_seq is not None and cmd_seq is not None
        st, sseq = st_seq
        cmd, cseq = cmd_seq
        self.assertEqual((sseq, cseq), (2, 2))
        self.assertEqual(st, abi.State(123456789012, (1.5, -2.25, 3.0), (0.5, 0.25, -0.125),
                                       (1.0, 0.0, 0.0, 0.0), (0.0625, -0.5, 2.0)))
        self.assertEqual(cmd, abi.Cmd(987654321, (0.25, 0.5, 0.75, 1.0), 42))
        br.release()

    def test_python_writes_c_reads(self) -> None:
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        br.init_header()
        br.write_state(abi.State(5, (1.0, 2.0, 3.0), (-1.0, -2.0, -3.0), (0.5, 0.5, 0.5, 0.5),
                                 (0.25, 0.125, 4.0)))
        br.write_state(abi.State(6, (1.0, 2.0, 3.0), (-1.0, -2.0, -3.0), (0.5, 0.5, 0.5, 0.5),
                                 (0.25, 0.125, 4.0)))
        br.write_cmd(abi.Cmd(77, (0.1875, 0.375, 0.625, 0.875), 9))
        br.release()
        img = Path(self.tmp.name) / "py_wrote.bin"
        img.write_bytes(bytes(buf))
        c = self.run_tool("read", str(img))
        self.assertEqual((c["magic"], c["version"]), (abi.MAGIC, abi.ABI_VERSION))
        self.assertEqual((c["state_ok"], c["cmd_ok"]), (1, 1))
        self.assertEqual((c["state_seq"], c["cmd_seq"]), (4, 2))
        self.assertEqual(c["sim_time_ns"], 6)
        self.assertEqual(c["pos"], [1.0, 2.0, 3.0])
        self.assertEqual(c["vel"], [-1.0, -2.0, -3.0])
        self.assertEqual(c["quat"], [0.5, 0.5, 0.5, 0.5])
        self.assertEqual(c["omega"], [0.25, 0.125, 4.0])
        self.assertEqual(c["guest_mono_ns"], 77)
        self.assertEqual(c["motor"], [0.1875, 0.375, 0.625, 0.875])
        self.assertEqual(c["heartbeat"], 9)

    def test_c_seqlock_two_threads(self) -> None:
        exe = build(Path(self.tmp.name), "test_seqlock.c", ["-pthread"])
        out = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        print("\n    " + out.stdout.strip())
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


class PythonSeqlock(unittest.TestCase):
    def test_reader_gives_up_on_odd_sequence(self) -> None:
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        br.init_header()
        br.write_state(abi.State(1))
        self.assertIsNotNone(br.read_state())
        br._host_seq.value += 1          # simulate a writer stuck mid-update
        self.assertIsNone(br.read_state())
        br.release()

    def test_rejects_small_buffer_and_bad_header(self) -> None:
        with self.assertRaises(ValueError):
            abi.Bridge(bytearray(abi.SHM_MIN - 1))
        br = abi.Bridge(bytearray(abi.SHM_MIN))
        with self.assertRaises(ValueError):
            br.check_header()
        br.release()


if __name__ == "__main__":
    unittest.main()
