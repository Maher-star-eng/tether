#!/usr/bin/env python3
"""QNX environment exit check (CLAUDE.md section 6, Nov 23-25 row; docs/decisions.md ENV-05).

Boots the mkqnximage image through scripts/run-qemu.sh, uses the root shell the image starts on the
serial console, and checks:
  * the guest finishes its start-up
  * `pci-tool -v` lists 8086:25ab (i6300esb) and 1af4:1110 (ivshmem)
  * `pci-probe -d` finds both devices and reads, from BAR2, the marker the host wrote into the shared
    memory file before boot

It writes one JSON file with the versions and the evidence (CLAUDE.md section 5, item 6) and stops QEMU.
Build the image first: `make -C tools/probe && ./tether build`. Exit code 0 only if every check passes.
The boot time is one measurement, "QEMU/KVM nested in WSL2" (or whatever --label says), not a benchmark.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
COMMANDS = ["uname -a", "pci-tool -v", "/system/bin/pci-probe -d"]
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1bc")
END = "@@END@@"


class Console:
    """The QEMU process with its serial console on stdin/stdout."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc
        self.buf = bytearray()
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = os.read(self.proc.stdout.fileno(), 4096)
            if not chunk:
                return
            with self.lock:
                self.buf.extend(chunk)

    def size(self) -> int:
        with self.lock:
            return len(self.buf)

    def text(self, start: int = 0) -> str:
        with self.lock:
            data = bytes(self.buf[start:])
        return ANSI.sub(b"", data).replace(b"\r", b"").decode("utf-8", errors="replace")

    def wait_for(self, pattern: str, start: int, timeout: float) -> re.Match[str] | None:
        rx = re.compile(pattern)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            m = rx.search(self.text(start))
            if m:
                return m
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        return None

    def send(self, data: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(data.encode())
        self.proc.stdin.flush()

    def run(self, command: str, timeout: float = 60.0) -> tuple[str, str]:
        """Run one shell command in the guest; return (output, exit status as text)."""
        start = self.size()
        self.send(command + "\n")
        self.send(f"echo {END}$?\n")  # typed, it shows '$?'; only the real output is END plus digits
        m = self.wait_for(r"(?m)^" + re.escape(END) + r"(\d+)\s*$", start, timeout)
        out = self.text(start)
        if not m:
            return out, "timeout"
        out = out[:m.start()]
        # The guest tty echoes what was typed: drop the command line and the typed marker line.
        lines = [ln for ln in out.splitlines() if not ln.rstrip().endswith(f"echo {END}$?")]
        if lines and lines[0].strip() == command:
            lines = lines[1:]
        return "\n".join(lines).strip("\n"), m.group(1)


def pci_block(listing: str, vendor_device: str) -> str:
    """The pci-tool -v entry of one device (location line, ids, class)."""
    lines = listing.splitlines()
    for i, line in enumerate(lines):
        if f"vid/did: {vendor_device}" in line:
            return "\n".join(lines[max(i - 1, 0):i + 5]).strip()
    return ""


def hexdump_bytes(text: str) -> bytes:
    """Bytes from lines such as '0000: 54 45 ...  |TE...|' (pci-probe's BAR2 dump)."""
    data = bytearray()
    for line in text.splitlines():
        m = re.match(r"\s*[0-9a-f]{4}:((?: [0-9a-f]{2})+)", line)
        if m:
            data.extend(bytes.fromhex(m.group(1).replace(" ", "")))
    return bytes(data)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-qnx-check.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-qnx-check")
    ap.add_argument("--json", default=str(REPO / "results" / "env-qnx-boot.json"))
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)",
                    help="host description stored in the JSON; change it on another host")
    ap.add_argument("--sdp-version", default="8.0.6", help="stored in the JSON (see VERSIONS.md)")
    ap.add_argument("--boot-timeout", type=float, default=120.0)
    args = ap.parse_args(argv)

    marker = f"TETHER-HELLO-{int(time.time())}".encode()
    for stale in (args.qmp, args.shm):
        if os.path.exists(stale):
            os.unlink(stale)
    with open(args.shm, "wb") as f:
        f.truncate(4 * 1024 * 1024)
        f.write(marker)

    env = dict(os.environ, TETHER_QMP=args.qmp, TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
    runner = str(REPO / "scripts" / "run-qemu.sh")
    printed = subprocess.run([runner, "--print"], env=env, check=True, capture_output=True, text=True).stdout.strip()
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]

    started = time.monotonic()
    proc = subprocess.Popen([runner], cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0)
    console = Console(proc)
    outputs: dict[str, tuple[str, str]] = {}
    try:
        up = console.wait_for(r"Startup complete", 0, args.boot_timeout) is not None
        boot_seconds = round(time.monotonic() - started, 1)
        if up:
            console.send("\n")
            time.sleep(1.0)
            for command in COMMANDS:
                outputs[command] = console.run(command)
        boot_log = console.text()
    finally:
        try:
            console.send("\x01x")  # QEMU monitor: Ctrl-A x quits
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    uname = outputs.get("uname -a", ("", ""))[0]
    listing = outputs.get("pci-tool -v", ("", ""))[0]
    probe = outputs.get("/system/bin/pci-probe -d", ("", ""))[0]
    checks = {
        "guest_startup_complete": up,
        "pci_tool_lists_8086_25ab_i6300esb": "vid/did: 8086/25ab" in listing,
        "pci_tool_lists_1af4_1110_ivshmem": "vid/did: 1af4/1110" in listing,
        "pci_probe_found_2_of_2_devices": "found 2 of 2 devices" in probe,
        "bar2_marker_read_back_in_guest": marker in hexdump_bytes(probe),
    }
    result: dict[str, Any] = {
        "label": args.label,
        "qemu_version": qemu_version,
        "sdp_version": args.sdp_version,
        "guest_uname": uname,
        "boot_seconds_to_startup_complete": boot_seconds,
        "boot_timing_note": "one boot, QEMU start to the guest's 'Startup complete' line; not a benchmark",
        "marker_written_by_host": marker.decode(),
        "checks": checks,
        "pci_tool_excerpt": {"8086:25ab": pci_block(listing, "8086/25ab"), "1af4:1110": pci_block(listing, "1af4/1110")},
        "pci_probe_output": probe,
        "qemu_command": printed,
        "host": {"kernel": platform.release(), "python": platform.python_version()},
    }
    result["pass"] = all(checks.values())
    if not result["pass"]:
        result["guest_output_tail"] = boot_log[-2500:]
    text = json.dumps(result, indent=2)
    for private in (str(REPO), str(Path.home())):  # keep local paths and the user name out of results
        text = text.replace(private, "<repo>" if private == str(REPO) else "~")
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text + "\n")
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + name)
    print(qemu_version, "| guest:", uname, "| boot", boot_seconds, "s")
    print("wrote", out_path.relative_to(REPO) if out_path.is_relative_to(REPO) else out_path)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
