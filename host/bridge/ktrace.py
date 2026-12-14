#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host-side TETHER BlackBox (devp-ivshmem -T) Ring-0 BAR2 reader, .kev synthesizer, and classifier.

Provides:
  1. Pure-stdlib Python implementation of the non-destructive partial tracebuf_t _TRACECOOKIE sealer,
     zero-newline .kev synthesizer, and 4-mode forensic root-cause / PAUSE-01 classifier (exact
     wire-format and verdict parity with drivers/devp-ivshmem/ktrace_core.c).
  2. Optional ctypes acceleration backed by ktrace_core.c when a host C compiler is available,
     keeping live QMP WATCHDOG extraction under < 2 ms (< 5 ms budget) inside sim_bridge's 1 kHz loop.

All guest cycle/span fields remain on the guest RDTSC clock and host extraction latency is reported
separately on the host monotonic clock (CLOCK-01).
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
from typing import Any
import zlib

# BAR2 constants matching include/tether_ktrace.h byte-for-byte.
KTRACE_MAGIC: int = 0x52544B54          # "TKTR"
KTRACE_VERSION: int = 1
KEVMETA_MAGIC: int = 0x4D56454B         # "KEVM"
PREAMBLE_MAGIC: int = 0x4D455250        # "PREM"
AUTOPSY_MAGIC: int = 0x50545541         # "AUTP"
AUTOPSY_VERSION: int = 1

OFF_HDR: int = 0x012000
HDR_REGION_BYTES: int = 0x002000
OFF_AUTOPSY: int = 0x014000
AUTOPSY_REGION_BYTES: int = 0x004000
OFF_KEVMETA: int = 0x018000
KEVMETA_STRIDE: int = 0x008000
OFF_PREAMBLE: int = 0x028000
PREAMBLE_STRIDE: int = 0x00C000
OFF_BANK_A: int = 0x040000
OFF_BANK_B: int = 0x140000
BANK_BYTES: int = 0x100000
NUM_BANKS: int = 2
KTRACE_SHM_MIN: int = 0x240000

MAX_CPUS: int = 8
PID_MAX: int = 128
NAME_LEN: int = 24
PREAMBLE_BUFS: int = 2
MAX_SYSPAGE_BYTES: int = 32320
RESPAWN_PIDS_MAX: int = 8
SUMMARY_LEN: int = 216

TRACEBUFSIZE: int = 16384
TRACEHEADER_BYTES: int = 208
TRACELEMENTS: int = 1011
BUFS_PER_BANK: int = BANK_BYTES // TRACEBUFSIZE  # 64
TRACECOOKIE: int = 0xE6E6E6E6

STRUCT_MASK: int = 0x3 << 30
STRUCT_S: int = 0x0 << 30
STRUCT_CB: int = 0x1 << 30
STRUCT_CC: int = 0x2 << 30
STRUCT_CE: int = 0x3 << 30

CLASS_EMPTY: int = 0
CLASS_CONTROL: int = 1
CLASS_KERCALL: int = 2
CLASS_INT: int = 3
CLASS_PR_TH: int = 4
CLASS_SYSTEM: int = 5
CLASS_USER: int = 6
CLASS_COMM: int = 7
CLASS_MAX: int = 11

CONTROL_TIME: int = 1
CONTROL_BUFFER: int = 2
CONTROL_BUFFER_END: int = 4

TH_DEAD: int = 0
TH_RUNNING: int = 1
TH_READY: int = 2
TH_CREATE: int = 24
TH_DESTROY: int = 25
TH_MAX_STATE: int = 30
PR_CREATE: int = 64
PR_DESTROY: int = 128
PR_CREATE_NAME: int = 192
PR_DESTROY_NAME: int = 256

KER_SIGNAL_KILL: int = 26
KER_SIGNAL_KILL_SIGVAL: int = 33
COMM_SIGNAL: int = 9
USER_PUT_CMD: int = 21

VERDICT_NAMES: dict[int, str] = {
    0: "NONE",
    1: "VCPU_STARVATION",
    2: "SUPERVISOR_KILLED",
    3: "RESTART_STORM",
    4: "HYPERVISOR_VCPU_STEAL",
    5: "GUEST_PREEMPTION",
    6: "UNKNOWN_RESET",
}

# Struct formats matching include/tether_ktrace.h.
HDR_PREFIX_FMT: str = "<IIQBBBBBBHQQQQQIIIIII"
HDR_PREFIX_SIZE: int = struct.calcsize(HDR_PREFIX_FMT)  # 88 bytes
PID_ENTRY_FMT: str = "<ii24s"
PID_ENTRY_SIZE: int = struct.calcsize(PID_ENTRY_FMT)    # 32 bytes
HDR_TOTAL_SIZE: int = HDR_PREFIX_SIZE + PID_MAX * PID_ENTRY_SIZE  # 4184 bytes

KEVMETA_PREFIX_FMT: str = "<IIQQQII32s32s32s64s32s64s32s120s"
KEVMETA_PREFIX_SIZE: int = struct.calcsize(KEVMETA_PREFIX_FMT)   # 448 bytes

PREAMBLE_PREFIX_FMT: str = "<IIQII40s"
PREAMBLE_PREFIX_SIZE: int = struct.calcsize(PREAMBLE_PREFIX_FMT)  # 64 bytes

AUTOPSY_FMT: str = (
    "<IIQIIIIIIQQQQQQ"      # 0..88 (2 I + 1 Q + 6 I + 6 Q = 88 B)
    "iiII24s8I"             # 88..160 (culprit + cpu_hog_permille[8])
    "iiII24sQQII8i"         # 160..256 (victim + respawn_pids[8])
    "QQQIIII"               # 256..296 (PAUSE-01 gap metrics)
    "216s"                  # 296..512 (summary)
)
AUTOPSY_SIZE: int = struct.calcsize(AUTOPSY_FMT)
assert HDR_TOTAL_SIZE == 4184, f"HDR_TOTAL_SIZE={HDR_TOTAL_SIZE}"
assert KEVMETA_PREFIX_SIZE + MAX_SYSPAGE_BYTES == KEVMETA_STRIDE
assert AUTOPSY_SIZE == 512, f"AUTOPSY_SIZE={AUTOPSY_SIZE}"

_EVENT_FMT = struct.Struct("<IIII")
_TRACEHDR_FMT = struct.Struct("<QQIIII")


def _cstr(raw: bytes) -> str:
    nul = raw.find(b"\x00")
    if nul >= 0:
        raw = raw[:nul]
    return raw.decode("utf-8", errors="replace")


def _basename(path_or_name: str) -> str:
    s = path_or_name.strip().replace("\\", "/")
    if "/" in s:
        parts = [p for p in s.split("/") if p]
        s = parts[-1] if parts else ""
    head = s.split(" ")[0].split("\n")[0].split("\r")[0]
    cleaned = "".join(ch for ch in head if 0x21 <= ord(ch) <= 0x7E and ch not in ('"', "\\"))
    return cleaned[: NAME_LEN - 1]


def _cycles_to_ns(cycles: int, hz: int) -> int:
    if hz <= 0:
        return 0
    return (cycles // hz) * 1_000_000_000 + ((cycles % hz) * 1_000_000_000) // hz


def bank_offset(bank: int) -> int:
    return OFF_BANK_A if (bank & 1) == 0 else OFF_BANK_B


def compute_hdr_crc32(raw_prefix_88: bytes) -> int:
    if len(raw_prefix_88) < HDR_PREFIX_SIZE:
        return 0
    # Zero hdr_seq (offset 8..16) and hdr_crc32 (offset 76..80), matching ktrace_hdr_compute_crc32.
    patched = bytearray(raw_prefix_88[:HDR_PREFIX_SIZE])
    patched[8:16] = b"\x00" * 8
    patched[76:80] = b"\x00" * 4
    return zlib.crc32(patched) & 0xFFFFFFFF


def read_ktrace_hdr(buf: bytes | bytearray | memoryview) -> dict[str, Any] | None:
    """Seqlocked, CRC-verified read of struct tether_ktrace_hdr at BAR2 + 0x012000."""
    mv = memoryview(buf)
    if len(mv) < OFF_HDR + HDR_TOTAL_SIZE:
        return None
    for _ in range(4):
        (s1,) = struct.unpack_from("<Q", mv, OFF_HDR + 8)
        if s1 & 1:
            continue
        raw_hdr = bytes(mv[OFF_HDR : OFF_HDR + HDR_TOTAL_SIZE])
        (s2,) = struct.unpack_from("<Q", mv, OFF_HDR + 8)
        if s1 == s2:
            break
    else:
        return None

    vals = struct.unpack_from(HDR_PREFIX_FMT, raw_hdr, 0)
    magic, version = vals[0], vals[1]
    active_bank, frozen_bank, has_frozen, armed, clean_shutdown, num_cpus = vals[3:9]
    boot_nonce, boot_time_sec, cycles_per_sec, anchor_cycles, anchor_mono_ns = vals[10:15]
    reset_count, same_boot_restarts, pause_snap_count, hdr_crc32, pid_count = vals[15:20]

    if magic != KTRACE_MAGIC or version != KTRACE_VERSION:
        return None
    if active_bank >= NUM_BANKS or frozen_bank >= NUM_BANKS:
        return None
    if num_cpus == 0 or num_cpus > MAX_CPUS or cycles_per_sec == 0:
        return None
    if hdr_crc32 != compute_hdr_crc32(raw_hdr[:HDR_PREFIX_SIZE]):
        return None

    pids: dict[int, str] = {}
    off = HDR_PREFIX_SIZE
    for _ in range(PID_MAX):
        pid, _ppid, raw_name = struct.unpack_from(PID_ENTRY_FMT, raw_hdr, off)
        off += PID_ENTRY_SIZE
        if pid > 0:
            nm = _cstr(raw_name)
            if nm:
                pids[pid] = _basename(nm)

    return {
        "magic": magic,
        "version": version,
        "hdr_seq": vals[2],
        "active_bank": active_bank,
        "frozen_bank": frozen_bank,
        "has_frozen_autopsy": has_frozen,
        "armed": armed,
        "clean_shutdown": clean_shutdown,
        "num_cpus": num_cpus,
        "boot_nonce": boot_nonce,
        "boot_time_sec": boot_time_sec,
        "cycles_per_sec": cycles_per_sec,
        "anchor_cycles": anchor_cycles,
        "anchor_guest_mono_ns": anchor_mono_ns,
        "reset_count": reset_count,
        "same_boot_restarts": same_boot_restarts,
        "pause_snap_count": pause_snap_count,
        "pid_count": pid_count,
        "pids": pids,
    }


def unpack_autopsy_report(raw_512: bytes | memoryview) -> dict[str, Any] | None:
    return _unpack_autopsy_exact(raw_512)


def _unpack_autopsy_exact(raw_512: bytes | memoryview) -> dict[str, Any] | None:
    if len(raw_512) < AUTOPSY_SIZE:
        return None
    it = iter(struct.unpack_from(AUTOPSY_FMT, raw_512, 0))
    magic, version, seq, valid = next(it), next(it), next(it), next(it)
    if magic != AUTOPSY_MAGIC or version != AUTOPSY_VERSION or valid != 1 or (seq & 1):
        return None
    kind = int(next(it))
    verdict_code = int(next(it))
    bank = int(next(it))
    num_cpus = int(next(it))
    buffers_sealed = int(next(it))
    total_events = int(next(it))
    span_cycles = int(next(it))
    span_ns = int(next(it))
    cycles_per_sec = int(next(it))
    boot_nonce = int(next(it))
    captured_mono_ns = int(next(it))

    culprit_pid = int(next(it))
    culprit_tid = int(next(it))
    culprit_prio = int(next(it))
    culprit_policy = int(next(it))
    culprit_name = _cstr(next(it))
    hog_pm = [int(next(it)) for _ in range(MAX_CPUS)]

    victim_pid = int(next(it))
    victim_tid = int(next(it))
    victim_prio = int(next(it))
    signal_num = int(next(it))
    victim_name = _cstr(next(it))
    victim_starved_ns = int(next(it))
    kill_to_bite_ns = int(next(it))
    fc_frames = int(next(it))
    respawn_count = int(next(it))
    respawn_pids = [p for p in (int(next(it)) for _ in range(RESPAWN_PIDS_MAX)) if p > 0]

    trig_late_ns = int(next(it))
    max_gap_cycles = int(next(it))
    max_gap_ns = int(next(it))
    max_gap_cpu = int(next(it))
    events_in_gap = int(next(it))
    irqs_in_win = int(next(it))
    scan_dur_ns = int(next(it))
    summary = _cstr(next(it))

    return {
        "valid": 1,
        "kind": kind,
        "verdict_code": verdict_code,
        "verdict": VERDICT_NAMES.get(verdict_code, "UNKNOWN"),
        "bank": bank,
        "num_cpus": num_cpus,
        "buffers_sealed": buffers_sealed,
        "total_events": total_events,
        "span_cycles": span_cycles,
        "span_ns": span_ns,
        "cycles_per_sec": cycles_per_sec,
        "boot_nonce": boot_nonce,
        "captured_guest_mono_ns": captured_mono_ns,
        "culprit_pid": culprit_pid,
        "culprit_tid": culprit_tid,
        "culprit_prio": culprit_prio,
        "culprit_policy": culprit_policy,
        "culprit_name": culprit_name,
        "cpu_hog_permille": hog_pm,
        "victim_pid": victim_pid,
        "victim_tid": victim_tid,
        "victim_prio": victim_prio,
        "signal_num": signal_num,
        "victim_name": victim_name,
        "victim_ready_starved_ns": victim_starved_ns,
        "kill_to_bite_ns": kill_to_bite_ns,
        "flightctl_frames_after_kill": fc_frames,
        "respawn_count": respawn_count,
        "respawn_pids": respawn_pids,
        "trigger_tick_late_ns": trig_late_ns,
        "max_gap_cycles": max_gap_cycles,
        "max_gap_ns": max_gap_ns,
        "max_gap_cpu": max_gap_cpu,
        "events_in_gap": events_in_gap,
        "irqs_in_window": irqs_in_win,
        "scan_duration_ns": scan_dur_ns,
        "summary": summary,
    }


@dataclass
class SealedBuf:
    cpu: int
    seq: int
    num_events: int
    was_partial: bool
    first_tsc: int
    last_tsc: int
    payload: bytes


def seal_tracebuf_py(raw_16k: bytes | memoryview) -> SealedBuf | None:
    """Pure-Python mirror of ktrace_seal_tracebuf() (non-destructive on BAR2)."""
    if len(raw_16k) < TRACEBUFSIZE:
        return None
    _baddr, _nptr, flags, hdr_nev, seq, _ls13 = _TRACEHDR_FMT.unpack_from(raw_16k, 0)
    ev0 = _EVENT_FMT.unpack_from(raw_16k, TRACEHEADER_BYTES)
    h0 = ev0[0]
    if h0 == 0:
        return None
    st0 = h0 & STRUCT_MASK
    cpu = (h0 >> 24) & 0x3F
    cls0 = (h0 >> 10) & 0x1F
    code0 = h0 & 0x3FF
    if cpu >= MAX_CPUS or cls0 == CLASS_EMPTY or cls0 > CLASS_MAX:
        return None
    if st0 != STRUCT_S or cls0 != CLASS_CONTROL or code0 != CONTROL_TIME:
        return None

    cur_msb = ev0[2] << 32
    first_tsc = cur_msb | ev0[1]
    last_tsc = first_tsc

    ev1 = _EVENT_FMT.unpack_from(raw_16k, TRACEHEADER_BYTES + 16)
    h1 = ev1[0]
    has_ctrl_buf = (
        (h1 & STRUCT_MASK) == STRUCT_S
        and ((h1 >> 10) & 0x1F) == CLASS_CONTROL
        and (h1 & 0x3FF) == CONTROL_BUFFER
    )
    if has_ctrl_buf:
        seq = ev1[2]

    max_scan = TRACELEMENTS
    if (flags & 0x30000) == 0 and 0 < hdr_nev <= TRACELEMENTS:
        max_scan = hdr_nev

    events: list[tuple[int, int, int, int]] = [ev0]
    start_idx = 1
    if has_ctrl_buf:
        cand1 = cur_msb | ev1[1]
        if cand1 >= last_tsc:
            last_tsc = cand1
        events.append(ev1)
        start_idx = 2

    found_end = False
    in_combine = False
    combine_start = 0

    for idx in range(start_idx, max_scan):
        ev = _EVENT_FMT.unpack_from(raw_16k, TRACEHEADER_BYTES + idx * 16)
        hdr = ev[0]
        if hdr == 0:
            break
        ev_cpu = (hdr >> 24) & 0x3F
        cls = (hdr >> 10) & 0x1F
        code = hdr & 0x3FF
        st = hdr & STRUCT_MASK
        if ev_cpu != cpu or cls == CLASS_EMPTY or cls > CLASS_MAX:
            break

        if st == STRUCT_S:
            if in_combine:
                del events[combine_start:]
                in_combine = False
                break
            if cls == CLASS_CONTROL and code == CONTROL_BUFFER_END:
                if ev[2] == TRACECOOKIE and ev[3] == TRACECOOKIE:
                    cand_end = cur_msb | ev[1]
                    if cand_end >= last_tsc:
                        last_tsc = cand_end
                        events.append(ev)
                        found_end = True
                break
            if cls == CLASS_CONTROL and code == CONTROL_TIME:
                new_msb = ev[2] << 32
                cand = new_msb | ev[1]
                if cand < last_tsc:
                    break
                cur_msb = new_msb
                last_tsc = cand
            else:
                cand = cur_msb | ev[1]
                if cand < last_tsc:
                    break
                last_tsc = cand
            events.append(ev)
        elif st == STRUCT_CB:
            if in_combine:
                del events[combine_start:]
                in_combine = False
                break
            cand = cur_msb | ev[1]
            if cand < last_tsc:
                break
            last_tsc = cand
            in_combine = True
            combine_start = len(events)
            events.append(ev)
        elif st == STRUCT_CC:
            if not in_combine:
                break
            events.append(ev)
        else:  # STRUCT_CE
            if not in_combine:
                break
            events.append(ev)
            in_combine = False

    if in_combine:
        del events[combine_start:]

    was_partial = not found_end
    if not found_end:
        if len(events) >= TRACELEMENTS:
            events.pop()
        end_hdr = STRUCT_S | ((cpu & 0x3F) << 24) | (CLASS_CONTROL << 10) | CONTROL_BUFFER_END
        events.append((end_hdr, last_tsc & 0xFFFFFFFF, TRACECOOKIE, TRACECOOKIE))

    final_count = len(events)
    if has_ctrl_buf and final_count >= 2:
        b0, b1, b2, _b3 = events[1]
        events[1] = (b0, b1, b2, final_count)

    payload = b"".join(_EVENT_FMT.pack(*e) for e in events)
    return SealedBuf(
        cpu=cpu,
        seq=seq,
        num_events=final_count,
        was_partial=was_partial,
        first_tsc=first_tsc,
        last_tsc=last_tsc,
        payload=payload,
    )


def format_kev_header_py(raw_kevmeta: bytes | memoryview) -> tuple[bytes, bytes]:
    """Return (ascii_header_bytes_zero_newlines, syspage_raw_bytes) matching ktrace_format_kev_header."""
    if len(raw_kevmeta) < KEVMETA_STRIDE:
        raise ValueError("kevmeta region truncated")
    vals = struct.unpack_from(KEVMETA_PREFIX_FMT, raw_kevmeta, 0)
    magic, valid, _cap_ep, _boot_ep, cycles_per_sec, num_cpus, syspage_len = vals[:7]
    if magic != KEVMETA_MAGIC or valid != 1:
        raise ValueError("kevmeta not valid")
    if syspage_len == 0 or syspage_len > MAX_SYSPAGE_BYTES or cycles_per_sec == 0:
        raise ValueError(f"invalid syspage_len={syspage_len} or cycles_per_sec={cycles_per_sec}")
    if num_cpus == 0 or num_cpus > MAX_CPUS:
        raise ValueError(f"invalid num_cpus={num_cpus}")

    fields = [_cstr(x) for x in vals[7:14]]
    for f in fields:
        if "\n" in f or "\r" in f:
            raise ValueError("newline prohibited in .kev header field")
    date_s, boot_s, sysname, nodename, release, version, machine = fields

    date_val = date_s or "Thu Jan 01 00:00:00 1970"
    bdate_val = boot_s or date_val
    hdr_str = (
        "TRACE_HEADER_BEGIN::"
        f"TRACE_DATE::{date_val}"
        "TRACE_VER_MAJOR::2"
        "TRACE_VER_MINOR::01"
        "TRACE_LITTLE_ENDIAN::TRUE"
        "TRACE_ENCODING::16 byte events"
        f"TRACE_BOOT_DATE::{bdate_val}"
        f"TRACE_CYCLES_PER_SEC::{cycles_per_sec}"
        f"TRACE_CPU_NUM::{num_cpus}"
        f"TRACE_SYSNAME::{sysname or 'QNX'}"
        f"TRACE_NODENAME::{nodename or 'localhost'}"
        f"TRACE_SYS_RELEASE::{release or '8.0.0'}"
        f"TRACE_SYS_VERSION::{version or '2023/01/01-00:00:00UTC'}"
        f"TRACE_MACHINE::{machine or 'x86_64'}"
        f"TRACE_SYSPAGE_LEN::{syspage_len}"
        "TRACE_HEADER_END::"
    )
    syspage = bytes(memoryview(raw_kevmeta)[KEVMETA_PREFIX_SIZE : KEVMETA_PREFIX_SIZE + syspage_len])
    return hdr_str.encode("ascii"), syspage


def _seq_key_sort(bufs: list[SealedBuf]) -> list[SealedBuf]:
    # Chronological first_tsc sort matching C11 seq_comes_before (with per-CPU seq + cpu tie-break).
    ordered: list[SealedBuf] = []
    for cur in bufs:
        pos = len(ordered)
        while pos > 0:
            prev = ordered[pos - 1]
            diff = (cur.seq - prev.seq) & 0xFFFFFFFF
            if diff >= 0x80000000:
                diff -= 0x100000000
            if cur.first_tsc != prev.first_tsc:
                before = cur.first_tsc < prev.first_tsc
            elif diff != 0:
                before = diff < 0
            else:
                before = cur.cpu < prev.cpu
            if not before:
                break
            pos -= 1
        ordered.insert(pos, cur)
    return ordered


def export_kev_py(buf: bytes | bytearray | memoryview, bank: int) -> tuple[bytes, int, int]:
    """Pure-Python .kev synthesizer matching ktrace_export_kev() byte-for-byte."""
    b = bank & 1
    mv = memoryview(buf)
    km_off = OFF_KEVMETA + b * KEVMETA_STRIDE
    pre_off = OFF_PREAMBLE + b * PREAMBLE_STRIDE
    bnk_off = bank_offset(b)

    hdr_bytes, syspage_bytes = format_kev_header_py(mv[km_off : km_off + KEVMETA_STRIDE])

    raw_bank_bufs: list[SealedBuf] = []
    for i in range(BUFS_PER_BANK):
        off = bnk_off + i * TRACEBUFSIZE
        sb = seal_tracebuf_py(mv[off : off + TRACEBUFSIZE])
        if sb is not None:
            raw_bank_bufs.append(sb)
    ordered = _seq_key_sort(raw_bank_bufs)

    min_bank_tsc: dict[int, int] = {}
    bank_keys = {(sb.cpu, sb.seq) for sb in ordered}
    for sb in ordered:
        if sb.cpu not in min_bank_tsc or sb.first_tsc < min_bank_tsc[sb.cpu]:
            min_bank_tsc[sb.cpu] = sb.first_tsc

    chunks: list[bytes] = [hdr_bytes, syspage_bytes]
    total_bufs = 0
    total_events = 0

    earliest_tsc = min((sb.first_tsc for sb in ordered), default=0)

    pre_magic, pre_valid, _pnonce, num_boot_bufs, _pcount, _ = struct.unpack_from(
        PREAMBLE_PREFIX_FMT, mv, pre_off
    )
    if pre_magic == PREAMBLE_MAGIC and pre_valid == 1:
        nb = min(int(num_boot_bufs), PREAMBLE_BUFS)
        boot_arr_off = pre_off + PREAMBLE_PREFIX_SIZE + PID_MAX * PID_ENTRY_SIZE
        for i in range(nb):
            boff = boot_arr_off + i * TRACEBUFSIZE
            psb = seal_tracebuf_py(mv[boff : boff + TRACEBUFSIZE])
            if psb is None:
                continue
            if earliest_tsc == 0 or psb.first_tsc < earliest_tsc:
                earliest_tsc = psb.first_tsc
            if (psb.cpu, psb.seq) in bank_keys:
                continue
            if psb.cpu in min_bank_tsc and psb.last_tsc > min_bank_tsc[psb.cpu]:
                continue
            chunks.append(psb.payload)
            total_bufs += 1
            total_events += psb.num_events

        # Synthesize compact PROCCREATE_NAME directory buffer matching C11 ktrace_export_kev.
        d_lsb = earliest_tsc & 0xFFFFFFFF
        d_msb = (earliest_tsc >> 32) & 0xFFFFFFFF
        dir_evs: list[tuple[int, int, int, int]] = [
            (STRUCT_S | (CLASS_CONTROL << 10) | CONTROL_TIME, d_lsb, d_msb, 0),
            (STRUCT_S | (CLASS_CONTROL << 10) | CONTROL_BUFFER, d_lsb, 0, 0),
        ]
        emitted_pids = 0
        poff = pre_off + PREAMBLE_PREFIX_SIZE
        for _ in range(PID_MAX):
            pid, ppid, rname = struct.unpack_from(PID_ENTRY_FMT, mv, poff)
            poff += PID_ENTRY_SIZE
            if pid <= 1:
                continue
            clean = _basename(_cstr(rname))
            if not clean:
                continue
            raw_clean = clean.encode("ascii") + b"\x00"
            nchunks = max(1, (len(raw_clean) + 7) // 8)
            if len(dir_evs) + 1 + nchunks + 1 > TRACELEMENTS:
                break
            padded = raw_clean.ljust(nchunks * 8, b"\x00")
            eff_ppid = ppid if ppid > 0 else 1
            dir_evs.append(
                (
                    STRUCT_CB | (CLASS_PR_TH << 10) | PR_CREATE_NAME,
                    d_lsb,
                    eff_ppid & 0xFFFFFFFF,
                    pid & 0xFFFFFFFF,
                )
            )
            for ck in range(nchunks):
                st_bits = STRUCT_CE if (ck + 1 == nchunks) else STRUCT_CC
                w0, w1 = struct.unpack_from("<II", padded, ck * 8)
                dir_evs.append((st_bits | (CLASS_PR_TH << 10) | PR_CREATE_NAME, d_lsb, w0, w1))
            emitted_pids += 1

        if emitted_pids > 0:
            dir_evs.append(
                (STRUCT_S | (CLASS_CONTROL << 10) | CONTROL_BUFFER_END, d_lsb, TRACECOOKIE, TRACECOOKIE)
            )
            b0, b1, b2, _b3 = dir_evs[1]
            dir_evs[1] = (b0, b1, b2, len(dir_evs))
            chunks.append(b"".join(_EVENT_FMT.pack(*e) for e in dir_evs))
            total_bufs += 1
            total_events += len(dir_evs)

    for sb in ordered:
        chunks.append(sb.payload)
        total_bufs += 1
        total_events += sb.num_events

    return b"".join(chunks), total_bufs, total_events


def analyze_watchdog_py(buf: bytes | bytearray | memoryview, bank: int) -> dict[str, Any] | None:
    """Pure-Python 4-mode cross-reset forensic classifier matching ktrace_analyze_watchdog()."""
    hdr = read_ktrace_hdr(buf)
    if hdr is None:
        return None
    b = bank & 1
    mv = memoryview(buf)
    pre_off = OFF_PREAMBLE + b * PREAMBLE_STRIDE
    bnk_off = bank_offset(b)

    pids: dict[int, str] = {}
    pre_magic, pre_valid, pre_nonce, num_boot_bufs, _pcount, _ = struct.unpack_from(
        PREAMBLE_PREFIX_FMT, mv, pre_off
    )
    if pre_magic == PREAMBLE_MAGIC and pre_valid == 1:
        poff = pre_off + PREAMBLE_PREFIX_SIZE
        for _ in range(PID_MAX):
            pid, _ppid, rname = struct.unpack_from(PID_ENTRY_FMT, mv, poff)
            poff += PID_ENTRY_SIZE
            if pid > 0:
                nm = _cstr(rname)
                if nm:
                    pids[pid] = _basename(nm)
    else:
        pids.update(hdr["pids"])

    raw_bank_bufs: list[SealedBuf] = []
    for i in range(BUFS_PER_BANK):
        off = bnk_off + i * TRACEBUFSIZE
        sb = seal_tracebuf_py(mv[off : off + TRACEBUFSIZE])
        if sb is not None:
            raw_bank_bufs.append(sb)
    ordered = _seq_key_sort(raw_bank_bufs)
    if not ordered:
        return None

    min_tsc = min(sb.first_tsc for sb in ordered)
    max_tsc = max(sb.last_tsc for sb in ordered)
    hz = int(hdr["cycles_per_sec"]) or 1_000_000_000
    num_cpus = max(1, min(MAX_CPUS, int(hdr["num_cpus"])))
    win_start = (max_tsc - hz) if max_tsc > min_tsc + hz else min_tsc

    threads: dict[tuple[int, int], dict[str, Any]] = {}
    cpu_run: list[dict[str, int]] = [
        {"pid": 0, "tid": 0, "prio": 0, "policy": 0, "since": 0} for _ in range(MAX_CPUS)
    ]
    kicker_killed = False
    kill_sender_pid = 0
    kicker_victim_pid = 0
    kill_signo = 0
    kill_tsc = 0
    fc_frames_after_kill = 0
    fc_deaths = 0
    fc_pids: list[int] = []

    def _note_fc_pid(pid: int) -> None:
        if pid > 0 and pid not in fc_pids and len(fc_pids) < RESPAWN_PIDS_MAX:
            fc_pids.append(pid)

    for p_id, p_nm in sorted(pids.items()):
        if p_nm in ("flightctl", "flightctl-ai"):
            _note_fc_pid(p_id)

    def _get_th(pid: int, tid: int) -> dict[str, Any]:
        key = (pid, tid)
        t = threads.get(key)
        if t is None:
            t = {
                "pid": pid,
                "tid": tid,
                "prio": 0,
                "policy": 0,
                "in_ready": False,
                "ready_since": 0,
                "max_ready": 0,
                "win_cyc": [0] * MAX_CPUS,
            }
            threads[key] = t
        return t

    def _credit(c: int, end_tsc: int) -> None:
        if c >= MAX_CPUS:
            return
        cr = cpu_run[c]
        if cr["pid"] <= 0 or end_tsc <= cr["since"]:
            cr["since"] = end_tsc
            return
        t = _get_th(cr["pid"], cr["tid"])
        if cr["prio"]:
            t["prio"] = cr["prio"]
        if cr["policy"]:
            t["policy"] = cr["policy"]
        s = max(cr["since"], win_start)
        if end_tsc > s:
            t["win_cyc"][c] += end_tsc - s
        cr["since"] = end_tsc

    def _is_idle(pid: int, prio: int) -> bool:
        return pid <= 1 or prio == 0

    def _handle_ev(c: int, cls: int, code: int, tsc: int, w: list[int]) -> None:
        nonlocal kicker_killed, kill_sender_pid, kicker_victim_pid, kill_signo, kill_tsc
        nonlocal fc_frames_after_kill, fc_deaths

        if cls == CLASS_PR_TH:
            if code in (PR_CREATE_NAME, PR_DESTROY_NAME) and len(w) >= 3:
                ppid = struct.unpack("<i", struct.pack("<I", w[0]))[0]
                pid = struct.unpack("<i", struct.pack("<I", w[1]))[0]
                raw_s = b"".join(struct.pack("<I", x) for x in w[2:])
                nm = _basename(_cstr(raw_s))
                if pid > 0 and nm:
                    pids[pid] = nm
                if nm in ("flightctl", "flightctl-ai"):
                    _note_fc_pid(pid)
                    if code == PR_DESTROY_NAME:
                        fc_deaths += 1
                elif nm == "kicker" and code == PR_DESTROY_NAME:
                    kicker_killed = True
                    kicker_victim_pid = pid
                    if kill_tsc == 0 or tsc < kill_tsc:
                        kill_tsc = tsc
                _ = ppid
                return
            if code == PR_DESTROY and len(w) >= 2:
                pid = struct.unpack("<i", struct.pack("<I", w[1]))[0]
                nm = pids.get(pid, "")
                if nm in ("flightctl", "flightctl-ai"):
                    _note_fc_pid(pid)
                    fc_deaths += 1
                elif nm == "kicker":
                    kicker_killed = True
                    kicker_victim_pid = pid
                    if kill_tsc == 0 or tsc < kill_tsc:
                        kill_tsc = tsc
                return
            if (code <= TH_MAX_STATE or code in (TH_CREATE, TH_DESTROY)) and len(w) >= 2:
                pid = struct.unpack("<i", struct.pack("<I", w[0]))[0]
                tid = struct.unpack("<i", struct.pack("<I", w[1]))[0]
                prio = w[2] if len(w) >= 3 else 0
                pol = w[3] if len(w) >= 4 else 0
                nm = pids.get(pid, "")
                if nm in ("flightctl", "flightctl-ai"):
                    _note_fc_pid(pid)
                    if code in (TH_DEAD, TH_DESTROY) and tid == 1:
                        fc_deaths += 1
                    if kicker_killed and code == TH_RUNNING and tsc > kill_tsc:
                        fc_frames_after_kill += 1

                t = _get_th(pid, tid)
                if prio or (pid == 1 and len(w) >= 3):
                    t["prio"] = prio
                if pol:
                    t["policy"] = pol

                if code == TH_RUNNING:
                    _credit(c, tsc)
                    if t["in_ready"] and tsc > t["ready_since"]:
                        wait = tsc - t["ready_since"]
                        if wait > t["max_ready"]:
                            t["max_ready"] = wait
                    t["in_ready"] = False
                    if c < MAX_CPUS:
                        cpu_run[c] = {
                            "pid": pid,
                            "tid": tid,
                            "prio": t["prio"],
                            "policy": t["policy"],
                            "since": tsc,
                        }
                else:
                    if c < MAX_CPUS and cpu_run[c]["pid"] == pid and cpu_run[c]["tid"] == tid:
                        _credit(c, tsc)
                        cpu_run[c]["pid"] = 0
                        cpu_run[c]["tid"] = 0
                    if code == TH_READY:
                        if not t["in_ready"]:
                            t["in_ready"] = True
                            t["ready_since"] = tsc
                    else:
                        if t["in_ready"] and tsc > t["ready_since"]:
                            wait = tsc - t["ready_since"]
                            if wait > t["max_ready"]:
                                t["max_ready"] = wait
                        t["in_ready"] = False
            return

        if cls == CLASS_KERCALL and code in (KER_SIGNAL_KILL, KER_SIGNAL_KILL_SIGVAL):
            tpid, signo = 0, 0
            if len(w) >= 4:
                tpid = struct.unpack("<i", struct.pack("<I", w[1]))[0]
                signo = w[3]
            elif len(w) >= 2:
                tpid = struct.unpack("<i", struct.pack("<I", w[0]))[0]
                signo = w[1]
            if pids.get(tpid) == "kicker" and signo in (9, 15, 6):
                kicker_killed = True
                kicker_victim_pid = tpid
                kill_signo = signo
                if c < MAX_CPUS and cpu_run[c]["pid"] > 0:
                    kill_sender_pid = cpu_run[c]["pid"]
                if kill_tsc == 0 or tsc < kill_tsc:
                    kill_tsc = tsc
            return

        if cls == CLASS_COMM and code == COMM_SIGNAL and len(w) >= 2:
            tpid = struct.unpack("<i", struct.pack("<I", w[0]))[0]
            signo = w[1]
            if pids.get(tpid) == "kicker" and signo in (9, 15, 6):
                kicker_killed = True
                kicker_victim_pid = tpid
                kill_signo = signo
                if len(w) >= 5 and w[4] > 0:
                    kill_sender_pid = struct.unpack("<i", struct.pack("<I", w[4]))[0]
                elif kill_sender_pid <= 0 and c < MAX_CPUS and cpu_run[c]["pid"] > 0:
                    kill_sender_pid = cpu_run[c]["pid"]
                if kill_tsc == 0 or tsc < kill_tsc:
                    kill_tsc = tsc
            return

        if cls == CLASS_USER and code == USER_PUT_CMD:
            if kicker_killed and tsc > kill_tsc:
                fc_frames_after_kill += 1

    def _walk_payload(payload: bytes) -> None:
        msb = 0
        in_cb = False
        cb_hdr = 0
        cb_tsc = 0
        cb_words: list[int] = []
        for hdr_w, d0, d1, d2 in _EVENT_FMT.iter_unpack(payload):
            st = hdr_w & STRUCT_MASK
            cls = (hdr_w >> 10) & 0x1F
            code = hdr_w & 0x3FF
            cpu = (hdr_w >> 24) & 0x3F
            if st == STRUCT_S:
                in_cb = False
                if cls == CLASS_CONTROL and code == CONTROL_TIME:
                    msb = d1 << 32
                    continue
                if cls == CLASS_CONTROL:
                    continue
                _handle_ev(cpu, cls, code, msb | d0, [d1, d2])
            elif st == STRUCT_CB:
                in_cb = True
                cb_hdr = hdr_w
                cb_tsc = msb | d0
                cb_words = [d1, d2]
            elif in_cb and st in (STRUCT_CC, STRUCT_CE):
                cb_words.extend((d1, d2))
                if st == STRUCT_CE:
                    _handle_ev(
                        (cb_hdr >> 24) & 0x3F,
                        (cb_hdr >> 10) & 0x1F,
                        cb_hdr & 0x3FF,
                        cb_tsc,
                        cb_words,
                    )
                    in_cb = False

    if pre_magic == PREAMBLE_MAGIC and pre_valid == 1:
        nb = min(int(num_boot_bufs), PREAMBLE_BUFS)
        boot_arr_off = pre_off + PREAMBLE_PREFIX_SIZE + PID_MAX * PID_ENTRY_SIZE
        for i in range(nb):
            boff = boot_arr_off + i * TRACEBUFSIZE
            psb = seal_tracebuf_py(mv[boff : boff + TRACEBUFSIZE])
            if psb is not None:
                _walk_payload(psb.payload)

    total_events = 0
    for sb in ordered:
        total_events += sb.num_events
        _walk_payload(sb.payload)

    for c in range(num_cpus):
        _credit(c, max_tsc)
    for t in threads.values():
        if t["in_ready"] and max_tsc > t["ready_since"]:
            w = max_tsc - t["ready_since"]
            if w > t["max_ready"]:
                t["max_ready"] = w

    win_cycles = max(1, max_tsc - win_start)
    hog_th: dict[str, Any] | None = None
    hog_proc_cyc = 0
    hog_self_cyc = 0
    starved_th: dict[str, Any] | None = None
    starved_wait_cyc = 0

    for t in threads.values():
        nm = pids.get(t["pid"], "")
        if nm in ("kicker", "flightctl", "flightctl-ai") and t["max_ready"] > starved_wait_cyc:
            if (
                starved_th is None
                or nm == "kicker"
                or pids.get(starved_th["pid"], "") != "kicker"
            ):
                starved_th = t
                starved_wait_cyc = t["max_ready"]
        if _is_idle(t["pid"], t["prio"]):
            continue
        scyc = sum(t["win_cyc"][:num_cpus])
        pcyc = sum(
            sum(o["win_cyc"][:num_cpus])
            for o in threads.values()
            if o["pid"] == t["pid"] and not _is_idle(o["pid"], o["prio"])
        )
        if pcyc > hog_proc_cyc or (
            pcyc == hog_proc_cyc
            and pcyc > 0
            and (
                hog_th is None
                or scyc > hog_self_cyc
                or (scyc == hog_self_cyc and t["prio"] > hog_th["prio"])
            )
        ):
            hog_proc_cyc = pcyc
            hog_self_cyc = scyc
            hog_th = t

    hog_pm = [0] * MAX_CPUS
    max_hog_pm = 0
    if hog_th is not None:
        hpid = hog_th["pid"]
        for c in range(num_cpus):
            ccyc = sum(
                o["win_cyc"][c]
                for o in threads.values()
                if o["pid"] == hpid and not _is_idle(o["pid"], o["prio"])
            )
            pm = min(1000, (ccyc * 1000) // win_cycles)
            hog_pm[c] = int(pm)
            if pm > max_hog_pm:
                max_hog_pm = int(pm)

    starved_ns = _cycles_to_ns(starved_wait_cyc, hz)
    base_rep: dict[str, Any] = {
        "valid": 1,
        "kind": 1,
        "verdict_code": 6,
        "verdict": "UNKNOWN_RESET",
        "bank": b,
        "num_cpus": num_cpus,
        "buffers_sealed": len(ordered),
        "total_events": total_events,
        "span_cycles": max_tsc - min_tsc,
        "span_ns": _cycles_to_ns(max_tsc - min_tsc, hz),
        "cycles_per_sec": hz,
        "boot_nonce": int(pre_nonce if (pre_magic == PREAMBLE_MAGIC and pre_nonce) else hdr["boot_nonce"]),
        "captured_guest_mono_ns": 0,
        "culprit_pid": 0,
        "culprit_tid": 0,
        "culprit_prio": 0,
        "culprit_policy": 0,
        "culprit_name": "",
        "cpu_hog_permille": hog_pm,
        "victim_pid": 0,
        "victim_tid": 0,
        "victim_prio": 0,
        "signal_num": 0,
        "victim_name": "",
        "victim_ready_starved_ns": 0,
        "kill_to_bite_ns": 0,
        "flightctl_frames_after_kill": 0,
        "respawn_count": 0,
        "respawn_pids": [],
        "trigger_tick_late_ns": 0,
        "max_gap_cycles": 0,
        "max_gap_ns": 0,
        "max_gap_cpu": 0,
        "events_in_gap": 0,
        "irqs_in_window": 0,
        "scan_duration_ns": 0,
        "summary": "",
    }

    if hog_th is not None and max_hog_pm >= 700 and (hog_th["prio"] > 45 or starved_ns >= 100_000_000):
        base_rep["verdict_code"] = 1
        base_rep["verdict"] = "VCPU_STARVATION"
        base_rep["culprit_pid"] = hog_th["pid"]
        base_rep["culprit_tid"] = hog_th["tid"]
        base_rep["culprit_prio"] = hog_th["prio"]
        base_rep["culprit_policy"] = hog_th["policy"]
        base_rep["culprit_name"] = pids.get(hog_th["pid"], "unknown")
        if starved_th is not None:
            base_rep["victim_pid"] = starved_th["pid"]
            base_rep["victim_tid"] = starved_th["tid"]
            base_rep["victim_prio"] = starved_th["prio"]
            base_rep["victim_name"] = pids.get(starved_th["pid"], "kicker")
            base_rep["victim_ready_starved_ns"] = starved_ns
        base_rep["summary"] = (
            f"VCPU_STARVATION: {base_rep['culprit_name']} "
            f"(pid={base_rep['culprit_pid']} prio={base_rep['culprit_prio']}) "
            f"hogged vCPU0={hog_pm[0]}/vCPU1={hog_pm[1]} permille; "
            f"{base_rep['victim_name'] or 'kicker'} ready-starved {starved_ns / 1e6:.1f} ms"
        )
        return base_rep

    if kicker_killed:
        k2b_ns = _cycles_to_ns(max_tsc - kill_tsc, hz) if max_tsc > kill_tsc else 0
        base_rep["verdict_code"] = 2
        base_rep["verdict"] = "SUPERVISOR_KILLED"
        base_rep["culprit_pid"] = kill_sender_pid
        base_rep["culprit_name"] = pids.get(kill_sender_pid, "signal")
        base_rep["victim_pid"] = kicker_victim_pid
        base_rep["signal_num"] = kill_signo or 9
        base_rep["victim_name"] = pids.get(kicker_victim_pid, "kicker")
        base_rep["kill_to_bite_ns"] = k2b_ns
        base_rep["flightctl_frames_after_kill"] = fc_frames_after_kill
        base_rep["summary"] = (
            f"SUPERVISOR_KILLED: {base_rep['culprit_name']} (pid={kill_sender_pid}) "
            f"sent sig={base_rep['signal_num']} to {base_rep['victim_name']} "
            f"(pid={kicker_victim_pid}) {k2b_ns / 1e6:.1f} ms before bite "
            f"(flightctl active={fc_frames_after_kill} events)"
        )
        return base_rep

    storm_n = fc_deaths if fc_deaths >= len(fc_pids) else max(0, len(fc_pids) - 1)
    if storm_n >= 3 or len(fc_pids) >= 4:
        rcnt = storm_n if storm_n >= 3 else len(fc_pids)
        last_pid = fc_pids[-1] if fc_pids else 0
        base_rep["verdict_code"] = 3
        base_rep["verdict"] = "RESTART_STORM"
        base_rep["respawn_count"] = rcnt
        base_rep["respawn_pids"] = list(fc_pids)
        base_rep["victim_pid"] = last_pid
        base_rep["culprit_pid"] = last_pid
        base_rep["victim_name"] = "flightctl"
        base_rep["culprit_name"] = "flightctl"
        base_rep["summary"] = (
            f"RESTART_STORM: flightctl respawned/died {rcnt} times "
            f"({len(fc_pids)} distinct PIDs) -> too_many_recoveries escalation"
        )
        return base_rep

    base_rep["summary"] = (
        f"UNKNOWN_RESET: sealed {len(ordered)} buffers ({total_events} events) across "
        f"{base_rep['span_ns'] / 1e6:.1f} ms"
    )
    return base_rep


# ---- Optional ctypes fast-path (< 1 ms for full 1.0 MiB bank!) backed by ktrace_core.c ----

_C_LIB: ctypes.CDLL | None = None
_C_LIB_TRIED: bool = False
_C_LIB_DIR: tempfile.TemporaryDirectory[str] | None = None

_WRITE_CB_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)


def _load_c_fastpath() -> ctypes.CDLL | None:
    global _C_LIB, _C_LIB_TRIED, _C_LIB_DIR
    if _C_LIB_TRIED:
        return _C_LIB
    _C_LIB_TRIED = True

    repo = Path(__file__).resolve().parents[2]
    c_src = repo / "drivers" / "devp-ivshmem" / "ktrace_core.c"
    inc_dir = repo / "include"
    drv_dir = repo / "drivers" / "devp-ivshmem"
    cc = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
    if not cc or not c_src.is_file():
        return None

    ext = ".dll" if os.name == "nt" else ".so"
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    so_path = Path(tmp.name) / f"libktrace_core{ext}"
    cmd = [cc, "-std=c11", "-O2", "-shared"]
    if os.name != "nt":
        cmd.append("-fPIC")
    cmd.extend([f"-I{inc_dir}", f"-I{drv_dir}", "-o", str(so_path), str(c_src)])
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15.0)
        lib = ctypes.CDLL(str(so_path))
    except (OSError, subprocess.SubprocessError):
        tmp.cleanup()
        return None

    lib.ktrace_export_kev.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        _WRITE_CB_TYPE,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    lib.ktrace_export_kev.restype = ctypes.c_int

    lib.ktrace_analyze_watchdog.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint64,
        ctypes.c_void_p,
    ]
    lib.ktrace_analyze_watchdog.restype = ctypes.c_int

    _C_LIB_DIR = tmp
    _C_LIB = lib
    return _C_LIB


def warm_fastpath() -> bool:
    """Pre-compile ktrace_core.c shared library outside the 1 kHz loop so QMP extraction is < 1 ms."""
    return _load_c_fastpath() is not None


def extract_bank_c_or_py(
    buf: bytes | bytearray | memoryview,
    bank: int,
    *,
    force_python: bool = False,
) -> tuple[dict[str, Any], bytes] | None:
    """Non-destructively decode forensic autopsy + synthesize .kev bytes from BAR2 bank."""
    if len(buf) < KTRACE_SHM_MIN:
        return None
    hdr = read_ktrace_hdr(buf)
    if hdr is None:
        return None

    b = bank & 1
    lib = None if force_python else _load_c_fastpath()
    if lib is not None:
        mv = memoryview(buf)
        if mv.readonly:
            raw_copy = bytearray(mv[:KTRACE_SHM_MIN])
            c_arr = (ctypes.c_uint8 * KTRACE_SHM_MIN).from_buffer(raw_copy)
        else:
            c_arr = (ctypes.c_uint8 * KTRACE_SHM_MIN).from_buffer(mv)
        base_addr = ctypes.addressof(c_arr)

        hdr_ptr = ctypes.c_void_p(base_addr + OFF_HDR)
        km_ptr = ctypes.c_void_p(base_addr + OFF_KEVMETA + b * KEVMETA_STRIDE)
        pre_ptr = ctypes.c_void_p(base_addr + OFF_PREAMBLE + b * PREAMBLE_STRIDE)
        bnk_ptr = ctypes.c_void_p(base_addr + bank_offset(b))

        rep_buf = ctypes.create_string_buffer(AUTOPSY_SIZE)
        rc_a = lib.ktrace_analyze_watchdog(
            hdr_ptr, pre_ptr, bnk_ptr, BUFS_PER_BANK, b, 0, rep_buf
        )
        if rc_a != 0:
            return None
        rep = _unpack_autopsy_exact(rep_buf.raw)
        if rep is None:
            return None

        kev_chunks: list[bytes] = []

        @_WRITE_CB_TYPE
        def _cb(_ctx: int, data_ptr: int, nbytes: int) -> int:
            if nbytes > 0:
                kev_chunks.append(ctypes.string_at(data_ptr, nbytes))
            return 0

        c_bufs = ctypes.c_uint32(0)
        c_evs = ctypes.c_uint64(0)
        rc_k = lib.ktrace_export_kev(
            km_ptr, pre_ptr, bnk_ptr, BUFS_PER_BANK, _cb, None, ctypes.byref(c_bufs), ctypes.byref(c_evs)
        )
        if rc_k != 0:
            return None
        return rep, b"".join(kev_chunks)

    rep_py = analyze_watchdog_py(buf, b)
    if rep_py is None:
        return None
    kev_bytes, _nb, _ne = export_kev_py(buf, b)
    return rep_py, kev_bytes


def extract_on_qmp_watchdog(
    buf: bytes | bytearray | memoryview,
    kev_out_path: Path | None = None,
) -> dict[str, Any] | None:
    """Invoked on QMP WATCHDOG: if TKTR header is armed, decode crashed bank + write .kev in < 5 ms."""
    if len(buf) < KTRACE_SHM_MIN:
        return None
    t0_ns = time.perf_counter_ns()
    hdr = read_ktrace_hdr(buf)
    if hdr is None or hdr["armed"] != 1:
        return None

    crashed_bank = int(hdr["active_bank"]) & 1
    got = extract_bank_c_or_py(buf, crashed_bank)
    if got is None:
        return None
    rep, kev_bytes = got
    decode_done_ns = time.perf_counter_ns()

    written_path: str | None = None
    if kev_out_path is not None:
        kev_out_path.parent.mkdir(parents=True, exist_ok=True)
        kev_out_path.write_bytes(kev_bytes)
        written_path = kev_out_path.name

    total_done_ns = time.perf_counter_ns()
    return {
        "bank": crashed_bank,
        "verdict": rep["verdict"],
        "verdict_code": rep["verdict_code"],
        "culprit": rep["culprit_name"] or "none",
        "culprit_pid": rep["culprit_pid"],
        "culprit_prio": rep["culprit_prio"],
        "hog_pm": rep["cpu_hog_permille"][:2],
        "victim": rep["victim_name"] or "none",
        "victim_pid": rep["victim_pid"],
        "signal_num": rep["signal_num"],
        "starved_ms": round(rep["victim_ready_starved_ns"] / 1e6, 3),
        "kill_to_bite_ms": round(rep["kill_to_bite_ns"] / 1e6, 3),
        "flightctl_frames_after_kill": rep["flightctl_frames_after_kill"],
        "respawns": rep["respawn_count"],
        "respawn_pids": rep["respawn_pids"],
        "buffers": rep["buffers_sealed"],
        "events": rep["total_events"],
        "span_ms_guest_tsc": round(rep["span_ns"] / 1e6, 3),
        "kev_bytes": len(kev_bytes),
        "kev_file": written_path,
        "decode_ms_host": round((decode_done_ns - t0_ns) / 1e6, 3),
        "extract_ms_host": round((total_done_ns - t0_ns) / 1e6, 3),
        "summary": rep["summary"],
    }
