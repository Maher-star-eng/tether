#!/usr/bin/env python3
"""First run of the devp-ivshmem driver (/dev/tether0) in QEMU, scripted.

Boots the image through scripts/run-qemu.sh (ivshmem-plain on /dev/shm/tether), drives the guest's serial
console, runs `devp-ivshmem` and `tetherctl` from /system/bin, and plays the host side with
tools/killtest/shm_pingpong.py --period-us 2000 (the "publisher") and direct reads of the shared memory.
Steps, in this order, with the pass rule of each:

  1   `devp-ivshmem -v &` as root on zeroed shared memory: the start line has pci, ivpos and
      bar2_len >= 69640 (TETHER_SHM_MIN); /dev/tether0 exists with mode 0660
  2   no publisher: `stats` has host_present 0 and frames 0; `wait -t 0` gives EAGAIN; `wait -t 200000`
      gives ETIMEDOUT 190 to 300 ms (guest clock) after a `stats` line printed just before it
  3   publisher started: `wait` returns a frame with frame_no >= 1; `stats` has host_present 1
  4   `tetherctl echo -s 60 -r 50` against the publisher. GATE-01's 500 Hz limits: host frames missed,
      (frames_written - frames_echoed) / frames_written, <= 1 %; >= 495 answers/s; echo p99 < 10 ms.
      The echo is started first and the publisher runs for 55 s inside it, so that both counters cover
      the same window (a publisher running longer than the echo would count frames nobody was there to
      answer); the run is valid only if that nesting held. A default-priority run is recorded, and the
      numbers are put next to results/killtest-b-500hz-data.json.
  5   `echo -s 20 -r 50`; the publisher is killed (SIGKILL) at about 5 s and a new one started at about
      6 s. echo exits 0; host_restarts goes up by exactly 1; answer_gap_max_ns < host downtime + 500 ms
      (downtime: last host_seq change of the old publisher to the first frame of the new one, watched in
      the shared memory). So that a loop that never answers again cannot pass: the new publisher must see
      at least 5000 echoes.
  11  slog2info has the driver's start, host_appeared and host_restart lines and at least one stats line
      (captured here, from the instance of step 5)
  6   `flags safe`: the host reads hdr.flags (offset 24, uint32) == 1; `flags clear`: 0
  7   `event '{"event":"devp_test","n":1}'`: the ring (head 0x1000, tail 0x1004, buf 0x1008) holds exactly
      that text plus newline from the old head. Driver slain and started again; a second event lands right
      after the first (head continued). Then the host stores tail = head.
  8   uid 1000 cannot open /dev/tether0 (EACCES or EPERM); root can
  9   no publisher, no cached frame: of 9 background `wait -t 5000000`, exactly 8 block and one gets EBUSY;
      the 8 are slain and 8 new ones all block (no EBUSY), started less than 4 s after the first batch so
      that no old entry can have expired by itself
  10  one `wait -t 5000000` blocked, then `slay devp-ivshmem`: the client ends with an error other than
      ETIMEDOUT less than 1000 ms (guest clock) after a `stats` line printed just before the slay

The driver is restarted, with the first 4 KiB of the shared memory zeroed, before each echo run and before
step 9, so that its counters are per run and no cached frame is left over. At the first failed step the run
stops; the steps after it are recorded as "not run". It writes one JSON file with the versions, outputs and
timings (CLAUDE.md section 5, item 6); the serial transcript and the QMP log go to results/raw/. Timings
are "QEMU/KVM nested in WSL2" numbers: comparisons, not benchmarks.

Build first: `make -C drivers/devp-ivshmem && make -C tools/tetherctl`, then `./tether build`.
Exit code 0 only if every step passes.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import json
import mmap
import os
import platform
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
for sub in (("tools", "envcheck"), ("tools", "killtest"), ("tools", "wdtctl"), ("host", "qmp"), ("host", "bridge")):
    sys.path.insert(0, str(REPO.joinpath(*sub)))
import abi  # noqa: E402
from run_a import TimedConsole  # noqa: E402
from run_wdt_qemu import Qmp, Run, events_in, key_lines, last_event, sha256  # noqa: E402

DRIVER = "devp-ivshmem"
PUBLISHER = REPO / "tools" / "killtest" / "shm_pingpong.py"
KILLTEST_B = REPO / "results" / "killtest-b-500hz-data.json"
SHM_MIN = 69640                   # TETHER_SHM_MIN
TIMEOUT_WINDOW_MS = (190.0, 300.0)
MAX_MISSED_SHARE, MIN_RATE_HZ, MAX_ECHO_P99_NS = 0.01, 495.0, 10_000_000
PUBLISHER_S, ECHO_S = 55, 60
EVENT_1, EVENT_2 = '{"event":"devp_test","n":1}', '{"event":"devp_test","n":2}'
NONROOT = "1000:1000"

STEP_TITLES = {
    "1": "driver start", "2": "no host", "3": "host appears", "4": "echo at 500 Hz (GATE-01 limits)",
    "5": "host restart while echo runs", "6": "flags", "7": "event ring", "8": "permissions",
    "9": "waiter table and cleanup", "10": "driver death while a client waits", "11": "slog2info lines",
}


class StepFailed(Exception):
    pass


class Shm:
    """The host's view of the shared memory file."""

    def __init__(self, path: str) -> None:
        self.f = open(path, "r+b")
        self.mm = mmap.mmap(self.f.fileno(), 0)

    def u32(self, off: int) -> int:
        return struct.unpack_from("<I", self.mm, off)[0]

    def host_seq(self) -> int:
        return struct.unpack_from("<Q", self.mm, abi.OFF_HDR + 8)[0]

    def zero_header(self) -> None:
        self.mm[0:abi.OFF_EVRING] = bytes(abi.OFF_EVRING)  # the event ring is left alone

    def head_tail(self) -> tuple[int, int]:
        return self.u32(abi.OFF_EVRING), self.u32(abi.OFF_EVRING + 4)

    def ring(self, start: int, end: int) -> bytes:
        base = abi.OFF_EVRING + 8
        return bytes(self.mm[base + (start + k) % abi.EVRING_SIZE] for k in range((end - start) & 0xFFFFFFFF))

    def set_tail(self, value: int) -> None:
        struct.pack_into("<I", self.mm, abi.OFF_EVRING + 4, value)


class SeqMonitor:
    """Records (host monotonic ns, host_seq) at every change of host_seq."""

    def __init__(self, shm: Shm) -> None:
        self.shm = shm
        self.changes: list[tuple[int, int]] = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        last = self.shm.host_seq()
        while not self._stop.is_set():
            seq = self.shm.host_seq()
            if seq != last:
                self.changes.append((time.monotonic_ns(), seq))
                last = seq
            time.sleep(0.0005)

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=5)


class Devp(Run):
    def __init__(self, console: TimedConsole, qmp: Qmp, boot_timeout: float, shm_path: str) -> None:
        super().__init__(console, qmp, boot_timeout)
        self.shm_path = shm_path
        self.shm = Shm(shm_path)
        self.publishers: list[subprocess.Popen[str]] = []
        self.comparison: dict[str, Any] = {}
        self.guest: dict[str, str] = {}

    def step(self, n: str, checks: dict[str, bool], keys: list[str], outputs: dict[str, str], **extra: Any) -> None:
        if not self.record(n, STEP_TITLES[n], checks, keys, outputs, **extra):
            raise StepFailed(f"step {n} failed")

    # ---- host side ----
    def publisher(self, seconds: float) -> subprocess.Popen[str]:
        proc = subprocess.Popen([sys.executable, str(PUBLISHER), "--shm", self.shm_path, "--period-us", "2000",
                                 "--seconds", str(seconds)], cwd=REPO, stdout=subprocess.PIPE, text=True)
        self.publishers.append(proc)
        return proc

    def kill_publishers(self) -> None:
        for p in self.publishers:
            if p.poll() is None:
                p.kill()
                p.wait()

    # ---- guest side ----
    def ctl(self, args: str, timeout: float = 30.0) -> tuple[str, str]:
        return self.sh(f"./tetherctl {args}", timeout)

    def stats(self) -> tuple[dict[str, Any], str]:
        out, _ = self.ctl("stats")
        return last_event(out, "tetherctl", "stats"), out

    def processes(self, pattern: str) -> list[str]:
        out, _ = self.sh("pidin arg")
        rx = re.compile(r"^\s*\d+\s+\S*" + pattern)
        return [ln.strip() for ln in out.splitlines() if rx.search(ln)]

    def start_devp(self) -> str:
        mark = self.console.size()
        self.sh(f"./{DRIVER} -v &")
        self.console.wait_for(r'"src":"' + DRIVER + r'","event":"start"[^\n]*\}', mark, 15.0)
        time.sleep(0.3)
        return self.console.text(mark)

    def stop_devp(self) -> None:
        self.sh(f"slay {DRIVER}")
        time.sleep(0.7)
        if self.processes(re.escape(DRIVER) + r"(\s|$)") or self.sh("ls /dev/tether0")[1] == "0":
            raise StepFailed("the driver did not exit on slay")

    def restart_devp(self, zero: bool) -> str:
        self.stop_devp()
        if zero:
            self.shm.zero_header()
        return self.start_devp()

    def echo_end_line(self, mark: int, timeout: float) -> tuple[str, dict[str, Any], int | None]:
        """Wait for a background echo to finish: its exit status, JSON line and arrival time."""
        m = self.console.wait_for(r"(?m)^ECHO-EXIT=(\d+)", mark, timeout)
        rc = m.group(1) if m else "no exit line"
        return rc, last_event(self.console.text(mark), "tetherctl", "echo"), \
            self.time_of_line(b'"src":"tetherctl","event":"echo"', mark)

    def echo_run(self, rt: bool) -> dict[str, Any]:
        """One 60 s data-driven echo with the 55 s publisher nested inside it."""
        self.restart_devp(zero=True)
        mark = self.console.size()
        command = f"./tetherctl echo -s {ECHO_S}" + (" -r 50" if rt else "")
        self.sh(f"({command}; echo ECHO-EXIT=$?) &")
        t_echo = time.monotonic_ns()
        time.sleep(1.0)
        load_before = os.getloadavg()[0]
        t_pub_start = time.monotonic_ns()
        pub = self.publisher(PUBLISHER_S)
        out = pub.communicate(timeout=PUBLISHER_S + 30)[0]
        t_pub_end = time.monotonic_ns()
        rc, echo, t_echo_end = self.echo_end_line(mark, 40.0)
        host = json.loads(out.strip().splitlines()[-1])
        st, st_out = self.stats()
        written, echoed = host["frames_written"], host["frames_echoed"]
        got, skipped = echo.get("frames", 0), echo.get("skipped", 0)
        return {
            "guest_command": command, "host_command": f"shm_pingpong.py --seconds {PUBLISHER_S} --period-us 2000",
            "echo_exit": rc, "publisher_nested_inside_echo": t_echo < t_pub_start and t_echo_end is not None
                                                           and t_echo_end > t_pub_end,
            "echo_line_after_publisher_end_s": None if t_echo_end is None else round((t_echo_end - t_pub_end) / 1e9, 2),
            "host_loadavg_1m_before_after": [load_before, os.getloadavg()[0]],
            "metrics": {
                "host_frames_written": written, "host_frames_echoed": echoed,
                "host_missed_share_written_minus_echoed": round((written - echoed) / written, 6) if written else None,
                "answers_per_s_host": host.get("guest_update_rate_hz"),
                "echo_ns_p50": host.get("echo_ns_p50"), "echo_ns_p99": host.get("echo_ns_p99"),
                "echo_ns_max": host.get("echo_ns_max"), "host_late_ns_p99": host.get("host_late_ns_p99"),
                "guest_frames_answered": got, "guest_frames_skipped": skipped,
                "guest_skipped_share": round(skipped / (got + skipped), 6) if got + skipped else None,
                "guest_echo_timeouts_including_idle_edges": echo.get("timeouts"),
                "answer_gap_p50_ns_le": echo.get("answer_gap_p50_ns_le"),
                "answer_gap_p99_ns_le": echo.get("answer_gap_p99_ns_le"),
                "answer_gap_max_ns": echo.get("answer_gap_max_ns"),
                "driver_stats": {k: st.get(k) for k in ("ticks", "frames", "skipped", "busy", "host_restarts",
                                                        "wait_timeouts", "cmds", "tick_late_max_ns",
                                                        "interarrival_max_ns", "interarrival_hist")},
            },
            "echo_line": echo, "host_summary": host, "stats_output": st_out,
        }


def run_steps(r: Devp) -> None:
    c = r.console
    if c.wait_for(r"Startup complete", 0, r.boot_timeout) is None:
        raise RuntimeError("the guest did not finish its start-up")
    c.send("\n")
    time.sleep(1.0)
    r.guest["uname"] = r.sh("uname -a")[0]
    r.sh("cd /system/bin")

    # 1
    out = r.start_devp()
    ls, ls_rc = r.sh("ls -l /dev/tether0")
    start = last_event(out, DRIVER, "start")
    r.step("1", {
        "start_line_has_pci_and_ivpos": bool(start.get("pci")) and "ivpos" in start,
        "bar2_len_at_least_69640": start.get("bar2_len", 0) >= SHM_MIN,
        "dev_tether0_mode_0660": ls_rc == "0" and "crw-rw----" in ls and start.get("mode") == "0660",
    }, key_lines(out, '"event":"start"') + key_lines(ls, "/dev/tether0"), {"start": out, "ls": ls})

    # 2
    st, st_out = r.stats()
    out0, rc0 = r.ctl("wait -t 0")
    out2, rc2 = r.sh("./tetherctl stats; ./tetherctl wait -t 200000")
    e0, e2, ref = (last_event(out0, "tetherctl", "error"), last_event(out2, "tetherctl", "error"),
                   last_event(out2, "tetherctl", "stats"))
    ms = round((e2["t_mono_ns"] - ref["t_mono_ns"]) / 1e6, 1) if e2 and ref else None
    r.step("2", {
        "host_present_0_frames_0": st.get("host_present") == 0 and st.get("frames") == 0,
        "wait_0_EAGAIN": e0.get("errno_name") == "EAGAIN" and rc0 != "0",
        "wait_200000_ETIMEDOUT": e2.get("errno_name") == "ETIMEDOUT" and rc2 != "0",
        "timed_out_after_190_to_300_ms": ms is not None and TIMEOUT_WINDOW_MS[0] <= ms <= TIMEOUT_WINDOW_MS[1],
    }, key_lines(out0, '"event":"error"') + key_lines(out2, '"event":"error"') + [f"stats line -> ETIMEDOUT line: {ms} ms"],
        {"stats": st_out, "wait_0": out0, "wait_200000": out2}, timeout_after_ms_guest=ms)

    # 3
    pub = r.publisher(15)
    time.sleep(1.5)
    out_w, rc_w = r.ctl("wait")
    st, st_out = r.stats()
    pub.kill()
    pub.wait()
    frame = last_event(out_w, "tetherctl", "frame")
    r.step("3", {
        "wait_returns_frame_no_at_least_1": rc_w == "0" and frame.get("frame_no", 0) >= 1,
        "host_present_1": st.get("host_present") == 1,
    }, key_lines(out_w, '"event":"frame"') + [f"stats: host_present {st.get('host_present')}, frames {st.get('frames')}"],
        {"wait": out_w, "stats": st_out})

    # 4
    gate = r.echo_run(rt=True)
    m = gate["metrics"]
    checks = {
        "publisher_nested_inside_echo": gate["publisher_nested_inside_echo"],
        "host_frames_missed_at_most_1_percent": m["host_missed_share_written_minus_echoed"] is not None
                                                and m["host_missed_share_written_minus_echoed"] <= MAX_MISSED_SHARE,
        "answers_per_s_at_least_495": (m["answers_per_s_host"] or 0) >= MIN_RATE_HZ,
        "echo_p99_under_10_ms": m["echo_ns_p99"] is not None and m["echo_ns_p99"] < MAX_ECHO_P99_NS,
    }
    kt = json.loads(KILLTEST_B.read_text(encoding="utf-8"))["runs"]["gate_500hz_data_fifo50"]["metrics"]
    r.comparison["kill_test_b_data_driven_fifo50"] = {
        "missed_share_guest_side": kt["host_frames_missed_over_seen"], "answers_per_s_host": kt["guest_update_rate_hz"],
        "echo_ns_p99": kt["echo_ns_p99"]}
    r.comparison["note"] = ("kill test (b) measured missed frames on the guest side (its publisher ran longer than "
                            "the guest loop, so written minus echoed does not apply to it); one run each")

    def beside(run: dict[str, Any]) -> dict[str, Any]:
        mm = run["metrics"]
        return {"missed_share_host_side": mm["host_missed_share_written_minus_echoed"],
                "missed_share_guest_side": mm["guest_skipped_share"],
                "answers_per_s_host": mm["answers_per_s_host"], "echo_ns_p99": mm["echo_ns_p99"]}

    r.comparison["devp_ivshmem_echo_fifo50"] = beside(gate)
    ok = r.record("4", STEP_TITLES["4"], checks,
                  [f"FIFO 50: missed {m['host_missed_share_written_minus_echoed']} (host), {m['answers_per_s_host']} "
                   f"answers/s, echo p99 {m['echo_ns_p99']} ns; answer gap p50/p99/max {m['answer_gap_p50_ns_le']}/"
                   f"{m['answer_gap_p99_ns_le']}/{m['answer_gap_max_ns']} ns"], {}, gate_run_fifo50=gate)
    if not ok:
        raise StepFailed("step 4 failed")
    recorded = r.echo_run(rt=False)  # recorded only, decides nothing
    r.comparison["devp_ivshmem_echo_default_priority"] = beside(recorded)
    r.steps["4"]["recorded_run_default_priority"] = recorded

    # 5
    first = r.publisher(60)
    time.sleep(1.5)
    st0, st0_out = r.stats()
    monitor = SeqMonitor(r.shm)
    mark = c.size()
    r.sh("(./tetherctl echo -s 20 -r 50; echo ECHO-EXIT=$?) &")
    t_echo = time.monotonic()
    time.sleep(max(0.0, t_echo + 5.0 - time.monotonic()))
    first.kill()
    first.wait()
    t_killed = time.monotonic_ns()
    time.sleep(max(0.0, t_echo + 6.0 - time.monotonic()))
    second = r.publisher(18)
    rc, echo, _ = r.echo_end_line(mark, 40.0)
    st1, st1_out = r.stats()
    second_out = second.communicate(timeout=40)[0]
    monitor.stop()
    host2 = json.loads(second_out.strip().splitlines()[-1])
    old = [t for t, _ in monitor.changes if t <= t_killed]
    new = [t for t, seq in monitor.changes if t > t_killed and seq >= 2]
    downtime_ns = new[0] - old[-1] if old and new else None
    delta = st1.get("host_restarts", -1) - st0.get("host_restarts", 0) if st1 and st0 else None
    gap = echo.get("answer_gap_max_ns")
    r.step("5", {
        "echo_exit_0": rc == "0",
        "host_restarts_up_by_exactly_1": delta == 1,
        "downtime_measured": downtime_ns is not None,
        "answer_gap_max_under_downtime_plus_500_ms": gap is not None and downtime_ns is not None
                                                     and gap < downtime_ns + 500_000_000,
        "new_publisher_saw_at_least_5000_echoes": host2.get("frames_echoed", 0) >= 5000,
    }, [f"downtime {None if downtime_ns is None else round(downtime_ns / 1e6, 1)} ms (host), answer_gap_max "
        f"{None if gap is None else round(gap / 1e6, 1)} ms (guest), host_restarts +{delta}, exit {rc}, "
        f"echoes seen by the new publisher {host2.get('frames_echoed')}"] + key_lines(c.text(mark), '"event":"host_restart"'),
        {"echo": c.text(mark), "stats_before": st0_out, "stats_after": st1_out},
        host_downtime_ns=downtime_ns, echo_line=echo, second_publisher_summary=host2, host_restarts_delta=delta)

    # 11
    slog, _ = r.sh("slog2info", timeout=90)
    mine = [ln.strip() for ln in slog.splitlines() if "devp" in ln.lower()]
    needles = (("start_line", "start path="), ("host_appeared_line", "host_appeared"),
               ("host_restart_line", "host_restart count="), ("stats_line", "stats frames="))
    keys = [[ln for ln in mine if needle in ln][-1] for _, needle in needles if any(needle in ln for ln in mine)]
    r.step("11", {name: any(needle in ln for ln in mine) for name, needle in needles}, keys,
           {"slog2info_devp_lines": "\n".join(mine[-60:])}, devp_line_count=len(mine))

    # 6
    before = r.shm.u32(abi.OFF_HDR + 24)
    out_s, rc_s = r.ctl("flags safe")
    safe = r.shm.u32(abi.OFF_HDR + 24)
    out_c, rc_c = r.ctl("flags clear")
    clear = r.shm.u32(abi.OFF_HDR + 24)
    r.step("6", {"safe_gives_flags_1": rc_s == "0" and safe == 1, "clear_gives_flags_0": rc_c == "0" and clear == 0},
           [f"host reads hdr.flags: before {before}, after safe {safe}, after clear {clear}"],
           {"flags_safe": out_s, "flags_clear": out_c})

    # 7
    head0, tail0 = r.shm.head_tail()
    out_1, rc_1 = r.ctl(f"event '{EVENT_1}'")
    head1, _ = r.shm.head_tail()
    got1 = r.shm.ring(head0, head1) if (head1 - head0) & 0xFFFFFFFF <= 512 else b""
    restart_out = r.restart_devp(zero=False)
    head_after_restart, _ = r.shm.head_tail()
    out_2, rc_2 = r.ctl(f"event '{EVENT_2}'")
    head2, _ = r.shm.head_tail()
    got2 = r.shm.ring(head1, head2) if (head2 - head1) & 0xFFFFFFFF <= 512 else b""
    still1 = r.shm.ring(head0, head1) if got1 else b""
    r.shm.set_tail(head2)  # as the host consumer would
    r.step("7", {
        "first_event_exactly_text_plus_newline": rc_1 == "0" and got1 == EVENT_1.encode() + b"\n",
        "head_kept_across_driver_restart": head_after_restart == head1,
        "second_event_right_after_first": rc_2 == "0" and got2 == EVENT_2.encode() + b"\n",
        "first_event_still_intact": still1 == EVENT_1.encode() + b"\n",
    }, [f"head {head0} -> {head1} -> (restart) {head_after_restart} -> {head2}, tail was {tail0}",
        f"ring bytes 1: {got1!r}", f"ring bytes 2: {got2!r}"],
        {"event_1": out_1, "driver_restart": restart_out, "event_2": out_2},
        head=[head0, head1, head_after_restart, head2], tail_stored=r.shm.head_tail()[1])

    # 8
    who, _ = r.sh(f"on -u {NONROOT} id")
    out_u, rc_u = r.sh(f"on -u {NONROOT} /system/bin/tetherctl stats")
    out_uw, _ = r.sh(f"on -u {NONROOT} /system/bin/tetherctl flags safe")
    out_r, rc_r = r.ctl("stats")
    eu, euw = last_event(out_u, "tetherctl", "error"), last_event(out_uw, "tetherctl", "error")
    r.step("8", {
        "command_ran_as_uid_1000": "uid=1000" in who,
        "nonroot_read_open_refused": eu.get("op") == "open" and eu.get("errno_name") in ("EACCES", "EPERM"),
        "nonroot_write_open_refused": euw.get("op") == "open" and euw.get("errno_name") in ("EACCES", "EPERM")
                                      and r.shm.u32(abi.OFF_HDR + 24) == 0,
        "root_works": rc_r == "0" and bool(last_event(out_r, "tetherctl", "stats")),
    }, key_lines(who, "uid=") + key_lines(out_u, '"event":"error"') + key_lines(out_uw, '"event":"error"'),
        {"id_as_user": who, "stats_as_user": out_u, "flags_as_user": out_uw, "stats_as_root": out_r},
        nonroot_errno=eu.get("errno_name"), nonroot_errno_value=eu.get("errno"), nonroot_exit_status=rc_u)

    # 9
    r.restart_devp(zero=True)
    st, _ = r.stats()
    waiting = r"tetherctl wait"
    mark = c.size()
    t_batch1 = time.monotonic()
    r.sh("for i in 1 2 3 4 5 6 7 8 9; do ./tetherctl wait -t 5000000 & done")
    time.sleep(0.5)
    blocked1 = r.processes(waiting)
    busy1 = [e for e in events_in(c.text(mark), "tetherctl", "error") if e.get("errno_name") == "EBUSY"]
    errors1 = events_in(c.text(mark), "tetherctl", "error")
    r.sh("slay -f tetherctl")
    time.sleep(0.5)
    after_slay = r.processes(waiting)
    mark2 = c.size()
    second_after_s = round(time.monotonic() - t_batch1, 2)
    r.sh("for i in 1 2 3 4 5 6 7 8; do ./tetherctl wait -t 5000000 & done")
    time.sleep(0.5)
    blocked2 = r.processes(waiting)
    errors2 = events_in(c.text(mark2), "tetherctl", "error")
    r.sh("slay -f tetherctl")
    time.sleep(0.5)
    left = r.processes(waiting)
    st_end, st_end_out = r.stats()
    r.step("9", {
        "no_cached_frame_at_the_start": st.get("frames") == 0 and st.get("host_present") == 0,
        "8_block_and_the_9th_gets_EBUSY": len(blocked1) == 8 and len(busy1) == 1 and len(errors1) == 1,
        "slain_clients_are_gone": not after_slay,
        "second_batch_started_less_than_4_s_after_the_first": second_after_s < 4.0,
        "8_new_clients_all_block": len(blocked2) == 8 and not errors2,
        "all_killed_at_the_end": not left,
    }, [f"first batch: {len(blocked1)} blocked, {len(busy1)} EBUSY; second batch {second_after_s} s later: "
        f"{len(blocked2)} blocked, {len(errors2)} errors"] + [json.dumps(e) for e in busy1],
        {"first_batch": c.text(mark)[:4000], "stats_end": st_end_out}, second_batch_after_s=second_after_s,
        wait_timeouts_at_end=st_end.get("wait_timeouts"))

    # 10
    mark = c.size()
    r.sh("./tetherctl wait -t 5000000 &")
    time.sleep(0.3)
    blocked = r.processes(waiting)
    r.sh(f"./tetherctl stats; slay {DRIVER}")
    c.wait_for(r'"src":"tetherctl","event":"error"[^\n]*\}', mark, 8.0)
    time.sleep(0.5)
    full = c.text(mark)
    err = last_event(full, "tetherctl", "error")
    ref = last_event(full, "tetherctl", "stats")
    ms = round((err["t_mono_ns"] - ref["t_mono_ns"]) / 1e6, 1) if err and ref else None
    left = r.processes(waiting)
    driver_left = r.processes(re.escape(DRIVER) + r"(\s|$)")
    r.step("10", {
        "client_was_blocked_before_the_slay": len(blocked) == 1,
        "client_got_an_error_not_ETIMEDOUT": bool(err) and err.get("errno_name") != "ETIMEDOUT",
        "within_1000_ms": ms is not None and 0 <= ms < 1000.0,
        "client_and_driver_gone": not left and not driver_left,
    }, key_lines(full, '"event":"error"') + [f"stats line -> client error line: {ms} ms"], {"console": full},
        error_after_ms_guest=ms)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-devp.sock")
    ap.add_argument("--shm", default="/dev/shm/tether")
    ap.add_argument("--json", default=str(REPO / "results" / "devp-qemu.json"))
    ap.add_argument("--raw-dir", default=str(REPO / "results" / "raw"), help="serial transcript and QMP log (git-ignored)")
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    out_path = Path(args.json)
    if out_path.exists():
        print(f"{out_path.name} exists already; move it away or pass --json (a recorded run is not overwritten)")
        return 2

    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)

    def git(*cmd: str) -> str:
        return subprocess.run(["git", "-C", str(REPO), *cmd], capture_output=True, text=True).stdout.strip()

    code = {"commit": git("rev-parse", "--short", "HEAD"),
            "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "drivers", "include", "tools",
                                                  "scripts", "host"),
            "sha256_" + DRIVER: sha256(REPO / "drivers" / DRIVER / DRIVER),
            "sha256_tetherctl": sha256(REPO / "tools" / "tetherctl" / "tetherctl")}
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh")], cwd=REPO, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = TimedConsole(proc)
    qmp = Qmp(args.qmp)
    r = Devp(console, qmp, args.boot_timeout, args.shm)

    aborted = None
    try:
        run_steps(r)
    except StepFailed as err:
        aborted = f"stopped: {err}"
        print(aborted)
    except (RuntimeError, IndexError, KeyError, OSError, ValueError, subprocess.TimeoutExpired) as err:
        aborted = repr(err)  # keep the evidence gathered so far
        print("aborted:", aborted)
    finally:
        r.kill_publishers()
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        raw_dir = Path(args.raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / "devp-qemu-serial.txt").write_text(console.text(), encoding="utf-8")
        with (raw_dir / "devp-qemu-qmp.jsonl").open("w", encoding="utf-8") as log:
            for e in qmp.events:
                log.write(json.dumps({"src": "qmp", "event": e["event"], "data": e["data"], "qemu_ts": e["qemu_ts"]}) + "\n")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    order = [str(n) for n in range(1, 12)]
    for n in order:
        if n not in r.steps:
            r.steps[n] = {"title": STEP_TITLES[n], "result": "not run", "why": aborted or "not reached"}
    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": r.guest.get("uname", ""),
        "code": code,
        "transport": "ivshmem-plain, polling; publisher tools/killtest/shm_pingpong.py --period-us 2000",
        "pass_rules": {"step_texts": "module docstring of tools/tetherctl/run_devp_qemu.py",
                       "wait_timeout_window_ms": list(TIMEOUT_WINDOW_MS), "max_missed_share": MAX_MISSED_SHARE,
                       "min_answers_per_s": MIN_RATE_HZ, "max_echo_p99_ns_exclusive": MAX_ECHO_P99_NS},
        "timing_note": "QEMU/KVM nested in WSL2; one boot, one run each, comparisons only; guest and host clocks differ",
        "summary": {n: r.steps[n]["result"] for n in order},
        "side_by_side_with_kill_test_b": r.comparison,
        "steps": {n: r.steps[n] for n in order},
        "aborted": aborted,
        "qmp_events": [{"event": e["event"], "data": e["data"]} for e in qmp.events],
        "qmp_watcher": dict(qmp.state),
        "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count()},
    }
    unexpected = [e for e in qmp.events if e["event"] in ("RESET", "WATCHDOG", "GUEST_PANICKED")]
    result["pass"] = (aborted is None and bool(qmp.state["connected"]) and not unexpected
                      and all(v == "pass" for v in result["summary"].values()))
    text = json.dumps(result, indent=2)
    for private, public in ((str(REPO), "<repo>"), (str(Path.home()), "~")):  # no local paths or user name
        text = text.replace(private, public)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    print("summary:", result["summary"])
    print("side by side:", json.dumps(r.comparison))
    print("qmp events:", [e["event"] for e in qmp.events], "| pass:", result["pass"])
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path.name)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
