# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Python mirror of include/tether_bridge.h (bridge ABI version 1).

host/bridge/test_abi.py compiles a C tool against the header and checks that this module agrees
with it byte for byte. Change both together, and bump ABI_VERSION.

Memory ordering: the host is x86-64 only. CPython performs these stores in program order and
x86 (TSO) keeps stores visible in that order to the guest, so the seqlock writer needs no
explicit fences here. Sequence counters are accessed as single aligned 64-bit ctypes values.
"""
from __future__ import annotations

import ctypes
import struct
from dataclasses import dataclass
from typing import Any

MAGIC = 0x54455448  # "TETH"
ABI_VERSION = 1
FLAG_SAFE_STATE_REQ = 1 << 0

OFF_HDR = 0x0000
OFF_STATE = 0x0040
OFF_CMD = 0x0080
OFF_SYNC = 0x00C0
OFF_EVRING = 0x1000
EVRING_SIZE = 64 * 1024
EVRING_HEAD_OFF = OFF_EVRING + 0
EVRING_TAIL_OFF = OFF_EVRING + 4
EVRING_BUF_OFF = OFF_EVRING + 8
EVENT_MAX_LEN = 511
SHM_SIZE = 4 * 1024 * 1024
SEQ_READ_TRIES = 8

HDR_FMT = "<IIQQII"        # magic, version, host_seq, guest_seq, flags, reserved0
STATE_FMT = "<Q3f3f4f3fI"  # sim_time_ns, pos, vel, quat, omega, reserved0
CMD_FMT = "<Q4fII"         # guest_mono_ns, motor, heartbeat, reserved0
SYNC_FMT = "<QQ"           # guest_mono_ns, host_echo_ns

HDR_SIZE = struct.calcsize(HDR_FMT)
STATE_SIZE = struct.calcsize(STATE_FMT)
CMD_SIZE = struct.calcsize(CMD_FMT)
SYNC_SIZE = struct.calcsize(SYNC_FMT)
EVRING_STRUCT_SIZE = 8 + EVRING_SIZE
SHM_MIN = OFF_EVRING + EVRING_STRUCT_SIZE

# Field offsets inside each struct, checked against offsetof() in the C header.
HDR_OFFSETS = {"magic": 0, "version": 4, "host_seq": 8, "guest_seq": 16, "flags": 24}
STATE_OFFSETS = {"sim_time_ns": 0, "pos": 8, "vel": 20, "quat": 32, "omega": 48}
CMD_OFFSETS = {"guest_mono_ns": 0, "motor": 8, "heartbeat": 24}
SYNC_OFFSETS = {"guest_mono_ns": 0, "host_echo_ns": 8}

Vec3 = tuple[float, float, float]
Quat = tuple[float, float, float, float]


@dataclass
class State:
    sim_time_ns: int = 0
    pos: Vec3 = (0.0, 0.0, 0.0)
    vel: Vec3 = (0.0, 0.0, 0.0)
    quat: Quat = (1.0, 0.0, 0.0, 0.0)
    omega: Vec3 = (0.0, 0.0, 0.0)

    def pack(self) -> bytes:
        return struct.pack(STATE_FMT, self.sim_time_ns, *self.pos, *self.vel, *self.quat,
                           *self.omega, 0)

    @classmethod
    def unpack(cls, raw: bytes) -> State:
        v = struct.unpack(STATE_FMT, raw)
        return cls(v[0], tuple(v[1:4]), tuple(v[4:7]), tuple(v[7:11]),  # type: ignore[arg-type]
                   tuple(v[11:14]))  # type: ignore[arg-type]


@dataclass
class Cmd:
    guest_mono_ns: int = 0
    motor: Quat = (0.0, 0.0, 0.0, 0.0)
    heartbeat: int = 0

    def pack(self) -> bytes:
        return struct.pack(CMD_FMT, self.guest_mono_ns, *self.motor, self.heartbeat, 0)

    @classmethod
    def unpack(cls, raw: bytes) -> Cmd:
        v = struct.unpack(CMD_FMT, raw)
        return cls(v[0], tuple(v[1:5]), v[5])  # type: ignore[arg-type]


@dataclass
class EvringRead:
    records: list[bytes]
    resynced: bool = False
    skipped_bytes: int = 0


class Bridge:
    """Seqlocked access to a mapped bridge buffer (an mmap or bytearray of >= SHM_MIN bytes)."""

    def __init__(self, buf: Any) -> None:
        if len(buf) < SHM_MIN:
            raise ValueError(f"buffer is {len(buf)} bytes, need at least {SHM_MIN}")
        self._buf = buf
        self._host_seq = ctypes.c_uint64.from_buffer(buf, OFF_HDR + HDR_OFFSETS["host_seq"])
        self._guest_seq = ctypes.c_uint64.from_buffer(buf, OFF_HDR + HDR_OFFSETS["guest_seq"])

    def release(self) -> None:
        """Drop the ctypes views so the underlying mmap can be closed."""
        del self._host_seq
        del self._guest_seq

    # ---- header ----
    def init_header(self) -> None:
        struct.pack_into(HDR_FMT, self._buf, OFF_HDR, MAGIC, ABI_VERSION, 0, 0, 0, 0)

    def header(self) -> dict[str, int]:
        magic, version, host_seq, guest_seq, flags, _ = struct.unpack_from(HDR_FMT, self._buf, OFF_HDR)
        return {"magic": magic, "version": version, "host_seq": host_seq,
                "guest_seq": guest_seq, "flags": flags}

    def check_header(self) -> None:
        h = self.header()
        if h["magic"] != MAGIC or h["version"] != ABI_VERSION:
            raise ValueError(f"bad bridge header: magic=0x{h['magic']:08x} version={h['version']}")

    def set_flags(self, flags: int) -> None:
        struct.pack_into("<I", self._buf, OFF_HDR + HDR_OFFSETS["flags"], flags)

    # ---- seqlocked blocks ----
    @staticmethod
    def _write(seq: ctypes.c_uint64, buf: Any, off: int, raw: bytes) -> None:
        s = seq.value
        seq.value = s + 1
        buf[off:off + len(raw)] = raw
        seq.value = s + 2

    @staticmethod
    def _read(seq: ctypes.c_uint64, buf: Any, off: int, size: int) -> tuple[bytes, int] | None:
        for _ in range(SEQ_READ_TRIES):
            s1 = seq.value
            if s1 & 1:
                continue
            raw = bytes(buf[off:off + size])
            if seq.value == s1:
                return raw, s1
        return None

    def write_state(self, st: State) -> None:
        self._write(self._host_seq, self._buf, OFF_STATE, st.pack())

    def read_state(self) -> tuple[State, int] | None:
        r = self._read(self._host_seq, self._buf, OFF_STATE, STATE_SIZE)
        return None if r is None else (State.unpack(r[0]), r[1])

    def write_cmd(self, cmd: Cmd) -> None:
        self._write(self._guest_seq, self._buf, OFF_CMD, cmd.pack())

    def read_cmd(self) -> tuple[Cmd, int] | None:
        r = self._read(self._guest_seq, self._buf, OFF_CMD, CMD_SIZE)
        return None if r is None else (Cmd.unpack(r[0]), r[1])

    # ---- guest -> host event ring (BRIDGE-04) ----
    def read_events(self) -> EvringRead:
        """Consume complete newline-terminated records from the event ring (host consumer).

        Reads head and tail, never modifies head or buf, and advances tail only past the last
        complete newline-terminated record (or to head on corruption resync).
        """
        (head,) = struct.unpack_from("<I", self._buf, EVRING_HEAD_OFF)
        (tail,) = struct.unpack_from("<I", self._buf, EVRING_TAIL_OFF)
        used = (head - tail) & 0xFFFFFFFF
        if used == 0:
            return EvringRead(records=[], resynced=False, skipped_bytes=0)
        if used > EVRING_SIZE:
            struct.pack_into("<I", self._buf, EVRING_TAIL_OFF, head)
            return EvringRead(records=[], resynced=True, skipped_bytes=0)

        pos = tail % EVRING_SIZE
        first = min(used, EVRING_SIZE - pos)
        raw = bytes(self._buf[EVRING_BUF_OFF + pos : EVRING_BUF_OFF + pos + first])
        if first < used:
            raw += bytes(self._buf[EVRING_BUF_OFF : EVRING_BUF_OFF + (used - first)])

        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            if used == EVRING_SIZE:
                struct.pack_into("<I", self._buf, EVRING_TAIL_OFF, head)
                return EvringRead(records=[], resynced=True, skipped_bytes=used)
            return EvringRead(records=[], resynced=False, skipped_bytes=0)

        consumed = last_nl + 1
        records = [rec for rec in raw[:last_nl].split(b"\n") if rec]
        new_tail = (tail + consumed) & 0xFFFFFFFF
        struct.pack_into("<I", self._buf, EVRING_TAIL_OFF, new_tail)
        return EvringRead(records=records, resynced=False, skipped_bytes=0)

    def write_event(self, text: bytes) -> bool:
        """Append one record (text + b'\\n') to the event ring (guest producer; BRIDGE-04).

        Mirrors bridge_core_event(): raises ValueError for invalid text, returns False without
        writing if there is not enough room for the whole record, and never writes tail.
        """
        if not isinstance(text, (bytes, bytearray)):
            raise TypeError(f"text must be bytes, got {type(text).__name__}")
        n = len(text)
        if n == 0 or n > EVENT_MAX_LEN or b"\n" in text:
            raise ValueError(
                f"event text must be 1..{EVENT_MAX_LEN} bytes without newline (got {n} bytes)"
            )

        (head,) = struct.unpack_from("<I", self._buf, EVRING_HEAD_OFF)
        (tail,) = struct.unpack_from("<I", self._buf, EVRING_TAIL_OFF)
        used = (head - tail) & 0xFFFFFFFF
        if used > EVRING_SIZE:
            head = tail
            struct.pack_into("<I", self._buf, EVRING_HEAD_OFF, head)
            used = 0

        rec_len = n + 1
        free = EVRING_SIZE - used
        if free < rec_len:
            return False

        payload = bytes(text) + b"\n"
        pos = head % EVRING_SIZE
        first = min(rec_len, EVRING_SIZE - pos)
        self._buf[EVRING_BUF_OFF + pos : EVRING_BUF_OFF + pos + first] = payload[:first]
        if first < rec_len:
            self._buf[EVRING_BUF_OFF : EVRING_BUF_OFF + (rec_len - first)] = payload[first:]

        new_head = (head + rec_len) & 0xFFFFFFFF
        struct.pack_into("<I", self._buf, EVRING_HEAD_OFF, new_head)
        return True
