#!/usr/bin/env python3
"""QNX-free environment smoke test (docs/decisions.md ENV-02).

Boots QEMU through scripts/run-qemu.sh with no disk (SeaBIOS only), connects to QMP and checks:
  * query-kvm      -> KVM is enabled (the host really runs the guest with hardware acceleration)
  * query-status   -> the VM is running
  * query-pci      -> 8086:25ab (i6300esb) and 1af4:1110 (ivshmem) are present, with their BARs

Then it quits QEMU and writes one JSON file with the versions and the evidence (CLAUDE.md section 5,
item 6). It needs no QNX SDP. Exit code 0 only if every check passes.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "host" / "qmp"))
from qmp_watch import QmpClient, connect  # noqa: E402

WDT_ID = (0x8086, 0x25AB)
IVSHMEM_ID = (0x1AF4, 0x1110)


def command(client: QmpClient, sock: Any, name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Send one QMP command and return its 'return' value (events in between are skipped)."""
    msg: dict[str, Any] = {"execute": name}
    if arguments:
        msg["arguments"] = arguments
    sock.sendall(json.dumps(msg).encode() + b"\r\n")
    while True:
        msg = client.read_message(10.0)
        if msg is None:
            raise TimeoutError(f"no reply to {name}")
        if "return" in msg:
            return msg["return"]
        if "error" in msg:
            raise RuntimeError(f"{name} failed: {msg['error']}")


def find_pci(pci: list[dict[str, Any]], ids: tuple[int, int]) -> dict[str, Any] | None:
    for bus in pci:
        for dev in bus.get("devices", []):
            if (dev["id"]["vendor"], dev["id"]["device"]) == ids:
                return dev
    return None


def regions(dev: dict[str, Any] | None) -> list[dict[str, Any]]:
    """PCI regions as QMP lists them (existing BARs in order; the BAR number is not included)."""
    if dev is None:
        return []
    return [{"type": r["type"], "size": r["size"], "address": r.get("address"),
             "prefetch": r.get("prefetch"), "mem_type_64": r.get("mem_type_64")}
            for r in dev.get("regions", [])]


def bar_lines(info_pci: str, vendor_device: str) -> list[str]:
    """The 'BARn: ...' lines of one device from the monitor's `info pci` text (has BAR numbers)."""
    lines = info_pci.splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        if f"PCI device {vendor_device}" in line:
            for follow in lines[i + 1:]:
                if "BAR" in follow:
                    out.append(follow.strip())
                elif follow.strip().startswith("id ") or "Bus " in follow:
                    break
            break
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--qmp", default="/tmp/tether-qmp-smoke.sock")
    ap.add_argument("--shm", default="/dev/shm/tether-smoke")
    ap.add_argument("--json", default=str(REPO / "results" / "env-wsl2-smoke.json"))
    ap.add_argument("--label", default="QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)",
                    help="host description stored in the JSON; change it on another host")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "qemu-base.args"
        base.write_text("# no disk: SeaBIOS only\n-nographic\n-m\n256\n")
        env = dict(os.environ, TETHER_QEMU_BASE_ARGS=str(base), TETHER_QMP=args.qmp,
                   TETHER_SHM=args.shm, TETHER_SHM_SIZE="4M")
        runner = str(REPO / "scripts" / "run-qemu.sh")
        printed = subprocess.run([runner, "--print"], env=env, check=True,
                                 capture_output=True, text=True).stdout.strip()
        for stale in (args.qmp,):
            if os.path.exists(stale):
                os.unlink(stale)
        log = Path(tmp) / "qemu.out"
        with log.open("wb") as out:
            proc = subprocess.Popen([runner], env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT)
            result: dict[str, Any] = {}
            try:
                for _ in range(100):
                    if os.path.exists(args.qmp) or proc.poll() is not None:
                        break
                    time.sleep(0.1)
                if proc.poll() is not None:
                    raise RuntimeError(f"QEMU exited early (code {proc.returncode}):\n"
                                       + log.read_text(errors="replace"))
                sock = connect(f"unix:{args.qmp}", 5.0)
                client = QmpClient(sock)
                greeting = client.handshake()
                time.sleep(1.0)  # let SeaBIOS run a moment, to see the VM stay up
                version = command(client, sock, "query-version")
                kvm = command(client, sock, "query-kvm")
                status = command(client, sock, "query-status")
                pci = command(client, sock, "query-pci")
                info_pci = command(client, sock, "human-monitor-command",
                                   {"command-line": "info pci"})
                wdt = find_pci(pci, WDT_ID)
                ivs = find_pci(pci, IVSHMEM_ID)
                checks = {
                    "kvm_enabled": bool(kvm.get("enabled")),
                    "kvm_present": bool(kvm.get("present")),
                    "vm_running": status.get("status") == "running",
                    "pci_8086_25ab_i6300esb": wdt is not None,
                    "pci_1af4_1110_ivshmem": ivs is not None,
                }
                q = version["qemu"]
                result = {
                    "label": args.label,
                    "qemu_version": f"{q['major']}.{q['minor']}.{q['micro']}",
                    "qemu_package": version.get("package", ""),
                    "qmp_greeting_qemu": greeting["QMP"]["version"]["qemu"],
                    "query_kvm": kvm,
                    "query_status": status,
                    "i6300esb_regions": regions(wdt),
                    "ivshmem_regions": regions(ivs),
                    "i6300esb_info_pci_bars": bar_lines(info_pci, "8086:25ab"),
                    "ivshmem_info_pci_bars": bar_lines(info_pci, "1af4:1110"),
                    "checks": checks,
                    "qemu_command": printed,
                }
                try:
                    sock.sendall(b'{"execute": "quit"}\r\n')
                except OSError:
                    pass
            finally:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        qemu_output = log.read_text(errors="replace")
        for leftover in (args.shm, args.qmp):  # this run's own files only
            if os.path.exists(leftover):
                os.unlink(leftover)

    result["host"] = {"kernel": platform.release(), "python": platform.python_version()}
    result["pass"] = all(result["checks"].values())
    if not result["pass"]:
        result["qemu_output_tail"] = qemu_output[-1500:]  # the SeaBIOS/iPXE text is noise otherwise
    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2) + "\n")
    for name, ok in result["checks"].items():
        print(("PASS " if ok else "FAIL ") + name)
    print("QEMU", result["qemu_version"], "| kvm:", result["query_kvm"], "| status:",
          result["query_status"]["status"])
    print("wrote", out_path)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
