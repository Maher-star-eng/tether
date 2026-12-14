# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Unit tests for host/bridge/ktrace.py verifying byte-for-byte C11/Python .kev & autopsy parity."""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct
import sys
import tempfile
import unittest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import abi  # noqa: E402
import ktrace  # noqa: E402

HZ_2GHZ = 2_000_000_000


def _ms_cyc(ms: int) -> int:
    return ms * (HZ_2GHZ // 1000)


def _mk_hdr(st: int, cpu: int, cls: int, code: int) -> int:
    return st | ((cpu & 0x3F) << 24) | ((cls & 0x1F) << 10) | (code & 0x3FF)


def _put_ev(buf: bytearray, base_off: int, slot: int, h: int, d0: int, d1: int = 0, d2: int = 0) -> int:
    struct.pack_into(
        "<IIII",
        buf,
        base_off + ktrace.TRACEHEADER_BYTES + slot * 16,
        h & 0xFFFFFFFF,
        d0 & 0xFFFFFFFF,
        d1 & 0xFFFFFFFF,
        d2 & 0xFFFFFFFF,
    )
    return slot + 1


def _init_tracebuf(buf: bytearray, base_off: int, cpu: int, seq: int, tsc: int) -> int:
    buf[base_off : base_off + ktrace.TRACEBUFSIZE] = b"\x00" * ktrace.TRACEBUFSIZE
    struct.pack_into("<QQIIII", buf, base_off, 0, 0, 0x30000, 0, seq, 0)
    idx = _put_ev(
        buf,
        base_off,
        0,
        _mk_hdr(ktrace.STRUCT_S, cpu, ktrace.CLASS_CONTROL, ktrace.CONTROL_TIME),
        tsc & 0xFFFFFFFF,
        tsc >> 32,
        0,
    )
    idx = _put_ev(
        buf,
        base_off,
        idx,
        _mk_hdr(ktrace.STRUCT_S, cpu, ktrace.CLASS_CONTROL, ktrace.CONTROL_BUFFER),
        tsc & 0xFFFFFFFF,
        seq,
        0,
    )
    return idx


def _put_th_wide(
    buf: bytearray,
    base_off: int,
    slot: int,
    cpu: int,
    state: int,
    tsc: int,
    pid: int,
    tid: int,
    prio: int,
    policy: int = 1,
) -> int:
    slot = _put_ev(
        buf,
        base_off,
        slot,
        _mk_hdr(ktrace.STRUCT_S, cpu, ktrace.CLASS_CONTROL, ktrace.CONTROL_TIME),
        tsc & 0xFFFFFFFF,
        tsc >> 32,
        0,
    )
    slot = _put_ev(
        buf,
        base_off,
        slot,
        _mk_hdr(ktrace.STRUCT_CB, cpu, ktrace.CLASS_PR_TH, state),
        tsc & 0xFFFFFFFF,
        pid,
        tid,
    )
    slot = _put_ev(
        buf,
        base_off,
        slot,
        _mk_hdr(ktrace.STRUCT_CE, cpu, ktrace.CLASS_PR_TH, state),
        tsc & 0xFFFFFFFF,
        prio,
        policy,
    )
    return slot


def _build_base_shm(active_bank: int = 0) -> bytearray:
    shm = bytearray(ktrace.KTRACE_SHM_MIN)
    b = active_bank & 1

    # Write ktrace_hdr at 0x012000 with 4 seeded PIDs.
    pids = [(200, 1, b"kicker"), (300, 1, b"flightctl"), (400, 1, b"seu-inject"), (500, 1, b"slay")]
    prefix = bytearray(
        struct.pack(
            ktrace.HDR_PREFIX_FMT,
            ktrace.KTRACE_MAGIC,
            ktrace.KTRACE_VERSION,
            2,              # hdr_seq (even)
            b,              # active_bank
            0,              # frozen_bank
            0,              # has_frozen_autopsy
            1,              # armed
            0,              # clean_shutdown
            2,              # num_cpus
            0,              # reserved0
            0xCAFEBABE12345678,
            1_700_000_000,
            HZ_2GHZ,
            10 * HZ_2GHZ,
            5_000_000_000,
            0,
            0,
            0,
            0,              # placeholder CRC
            len(pids),
            0,
        )
    )
    crc = ktrace.compute_hdr_crc32(bytes(prefix))
    struct.pack_into("<I", prefix, 76, crc)
    shm[ktrace.OFF_HDR : ktrace.OFF_HDR + ktrace.HDR_PREFIX_SIZE] = prefix

    for idx, (pid, ppid, name) in enumerate(pids):
        struct.pack_into(
            ktrace.PID_ENTRY_FMT,
            shm,
            ktrace.OFF_HDR + ktrace.HDR_PREFIX_SIZE + idx * ktrace.PID_ENTRY_SIZE,
            pid,
            ppid,
            name.ljust(24, b"\x00"),
        )

    # Write kevmeta for bank b.
    km_off = ktrace.OFF_KEVMETA + b * ktrace.KEVMETA_STRIDE
    syspage = bytes((0x50 + (i & 0x3F)) for i in range(512))
    struct.pack_into(
        ktrace.KEVMETA_PREFIX_FMT,
        shm,
        km_off,
        ktrace.KEVMETA_MAGIC,
        1,
        1_700_000_010,
        1_700_000_000,
        HZ_2GHZ,
        2,
        len(syspage),
        b"Sun Dec 14 18:00:10 2026".ljust(32, b"\x00"),
        b"Sun Dec 14 18:00:00 2026".ljust(32, b"\x00"),
        b"QNX".ljust(32, b"\x00"),
        b"qnx-tether".ljust(64, b"\x00"),
        b"8.0.0".ljust(32, b"\x00"),
        b"2025/01/01".ljust(64, b"\x00"),
        b"x86_64".ljust(32, b"\x00"),
        b"\x00" * 120,
    )
    shm[km_off + ktrace.KEVMETA_PREFIX_SIZE : km_off + ktrace.KEVMETA_PREFIX_SIZE + len(syspage)] = syspage

    # Write preamble for bank b with 1 unique early boot buffer + seeded PIDs.
    pre_off = ktrace.OFF_PREAMBLE + b * ktrace.PREAMBLE_STRIDE
    struct.pack_into(
        ktrace.PREAMBLE_PREFIX_FMT,
        shm,
        pre_off,
        ktrace.PREAMBLE_MAGIC,
        1,
        0xCAFEBABE12345678,
        1,
        len(pids),
        b"\x00" * 40,
    )
    for idx, (pid, ppid, name) in enumerate(pids):
        struct.pack_into(
            ktrace.PID_ENTRY_FMT,
            shm,
            pre_off + ktrace.PREAMBLE_PREFIX_SIZE + idx * ktrace.PID_ENTRY_SIZE,
            pid,
            ppid,
            name.ljust(24, b"\x00"),
        )
    boot_buf0_off = pre_off + ktrace.PREAMBLE_PREFIX_SIZE + ktrace.PID_MAX * ktrace.PID_ENTRY_SIZE
    _init_tracebuf(shm, boot_buf0_off, 0, 1, 9 * HZ_2GHZ)
    return shm


class KtraceHostParityTests(unittest.TestCase):
    def test_bar2_layout_leaves_v1_abi_untouched(self) -> None:
        self.assertGreaterEqual(ktrace.OFF_HDR, abi.SHM_MIN)
        self.assertEqual(ktrace.OFF_HDR, 0x012000)
        self.assertEqual(ktrace.OFF_AUTOPSY, 0x014000)
        self.assertEqual(ktrace.OFF_KEVMETA, 0x018000)
        self.assertEqual(ktrace.OFF_PREAMBLE, 0x028000)
        self.assertEqual(ktrace.OFF_BANK_A, 0x040000)
        self.assertEqual(ktrace.OFF_BANK_B, 0x140000)
        self.assertEqual(ktrace.KTRACE_SHM_MIN, 0x240000)
        self.assertLessEqual(ktrace.KTRACE_SHM_MIN, abi.SHM_SIZE)

    def test_c11_and_python_byte_for_byte_kev_and_autopsy_parity_stall(self) -> None:
        self.assertTrue(ktrace.warm_fastpath(), "expected host C compiler for C11/Python parity check")
        shm = _build_base_shm(active_bank=0)
        t0 = 10 * HZ_2GHZ
        bnk = ktrace.OFF_BANK_A

        s0 = _init_tracebuf(shm, bnk + 0 * ktrace.TRACEBUFSIZE, 0, 10, t0)
        s0 = _put_th_wide(shm, bnk, s0, 0, ktrace.TH_RUNNING, t0 + _ms_cyc(1), 200, 1, 45)
        s0 = _put_th_wide(shm, bnk, s0, 0, ktrace.TH_READY, t0 + _ms_cyc(5), 200, 1, 45)
        s0 = _put_th_wide(shm, bnk, s0, 0, ktrace.TH_RUNNING, t0 + _ms_cyc(5), 400, 1, 255)
        s0 = _put_ev(
            shm,
            bnk,
            s0,
            _mk_hdr(ktrace.STRUCT_S, 0, ktrace.CLASS_CONTROL, ktrace.CONTROL_TIME),
            (t0 + _ms_cyc(1000)) & 0xFFFFFFFF,
            (t0 + _ms_cyc(1000)) >> 32,
        )
        s0 = _put_ev(
            shm,
            bnk,
            s0,
            _mk_hdr(ktrace.STRUCT_S, 0, ktrace.CLASS_INT, 7),
            (t0 + _ms_cyc(1000)) & 0xFFFFFFFF,
        )
        # Torn trailing multi-slot combine (_CB without _CE) must be trimmed identically by C11 & Python.
        _put_ev(
            shm,
            bnk,
            s0,
            _mk_hdr(ktrace.STRUCT_CB, 0, ktrace.CLASS_PR_TH, ktrace.PR_CREATE_NAME),
            (t0 + _ms_cyc(1000)) & 0xFFFFFFFF,
            1,
            777,
        )

        b1 = bnk + 1 * ktrace.TRACEBUFSIZE
        s1 = _init_tracebuf(shm, b1, 1, 11, t0)
        s1 = _put_th_wide(shm, b1, s1, 1, ktrace.TH_READY, t0 + _ms_cyc(5), 300, 1, 40)
        s1 = _put_th_wide(shm, b1, s1, 1, ktrace.TH_RUNNING, t0 + _ms_cyc(5), 400, 2, 255)
        s1 = _put_ev(
            shm,
            b1,
            s1,
            _mk_hdr(ktrace.STRUCT_S, 1, ktrace.CLASS_CONTROL, ktrace.CONTROL_TIME),
            (t0 + _ms_cyc(1000)) & 0xFFFFFFFF,
            (t0 + _ms_cyc(1000)) >> 32,
        )
        _put_ev(
            shm,
            b1,
            s1,
            _mk_hdr(ktrace.STRUCT_S, 1, ktrace.CLASS_INT, 7),
            (t0 + _ms_cyc(1000)) & 0xFFFFFFFF,
        )

        before_sha = hashlib.sha256(shm).hexdigest()
        res_c = ktrace.extract_bank_c_or_py(shm, 0, force_python=False)
        res_py = ktrace.extract_bank_c_or_py(shm, 0, force_python=True)
        after_sha = hashlib.sha256(shm).hexdigest()

        self.assertEqual(before_sha, after_sha, "extraction mutated BAR2 bytes")
        self.assertIsNotNone(res_c)
        self.assertIsNotNone(res_py)
        assert res_c is not None and res_py is not None

        rep_c, kev_c = res_c
        rep_py, kev_py = res_py
        self.assertEqual(kev_c, kev_py, "C11 and Python .kev outputs diverged")
        self.assertNotIn(b"\n", kev_c[: kev_c.index(b"TRACE_HEADER_END::") + 18])

        for key in (
            "verdict",
            "culprit_pid",
            "culprit_prio",
            "culprit_name",
            "cpu_hog_permille",
            "victim_pid",
            "victim_name",
            "victim_ready_starved_ns",
            "buffers_sealed",
            "total_events",
            "summary",
        ):
            self.assertEqual(rep_c[key], rep_py[key], f"mismatch on {key}")
        self.assertEqual(rep_c["verdict"], "VCPU_STARVATION")
        self.assertEqual(rep_c["culprit_name"], "seu-inject")
        self.assertEqual(rep_c["culprit_prio"], 255)
        self.assertEqual(rep_c["victim_name"], "kicker")

    def test_qmp_watchdog_extractor_under_5ms_on_full_64_buffer_bank(self) -> None:
        ktrace.warm_fastpath()
        shm = _build_base_shm(active_bank=1)
        t0 = 10 * HZ_2GHZ
        bnk = ktrace.OFF_BANK_B

        # Populate all 64 x 16 KiB buffers (KD-01 across 1,010 ms) to benchmark full-bank decode.
        for b_idx in range(ktrace.BUFS_PER_BANK):
            boff = bnk + b_idx * ktrace.TRACEBUFSIZE
            cpu = 0 if b_idx < 32 else 1
            btsc = t0 + _ms_cyc(b_idx * 16)
            slot = _init_tracebuf(shm, boff, cpu, 100 + b_idx, btsc)
            if b_idx == 0:
                slot = _put_th_wide(shm, boff, slot, 0, ktrace.TH_RUNNING, btsc + 1000, 500, 1, 10)
                slot = _put_ev(
                    shm,
                    boff,
                    slot,
                    _mk_hdr(ktrace.STRUCT_CB, 0, ktrace.CLASS_KERCALL, ktrace.KER_SIGNAL_KILL),
                    (btsc + 2000) & 0xFFFFFFFF,
                    0,
                    200,
                )
                slot = _put_ev(
                    shm,
                    boff,
                    slot,
                    _mk_hdr(ktrace.STRUCT_CE, 0, ktrace.CLASS_KERCALL, ktrace.KER_SIGNAL_KILL),
                    (btsc + 2000) & 0xFFFFFFFF,
                    0,
                    9,
                )
            for k in range(120):
                slot = _put_th_wide(
                    shm, boff, slot, cpu, ktrace.TH_RUNNING, btsc + 5000 + k * 500, 300, 1, 40
                )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            kev_out = Path(tmp) / "watchdog-bite.kev"
            out = ktrace.extract_on_qmp_watchdog(shm, kev_out)
            self.assertIsNotNone(out)
            assert out is not None
            self.assertEqual(out["verdict"], "SUPERVISOR_KILLED")
            self.assertEqual(out["culprit"], "slay")
            self.assertEqual(out["victim"], "kicker")
            self.assertEqual(out["buffers"], 64)
            self.assertTrue(kev_out.is_file())
            self.assertGreater(kev_out.stat().st_size, 300_000)
            self.assertLess(
                out["decode_ms_host"],
                5.0,
                f"expected < 5 ms full-bank QMP decode, got {out['decode_ms_host']} ms",
            )


if __name__ == "__main__":
    unittest.main()
