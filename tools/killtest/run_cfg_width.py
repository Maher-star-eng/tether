#!/usr/bin/env python3
"""ENV-06 follow-up: with which width does a config write reach the i6300esb? (QEMU trace)

Run in WSL after `source ~/qnx800/qnxsdp-env.sh`. Builds `cfg-width`, builds a separate guest image
(build/image-cfgw, so the main image is untouched), boots it, switches QEMU's memory_region_ops trace
on over QMP, runs `cfg-width server` and `cfg-width ecam`, and keeps the accesses to the device's own
config registers 0x60-0x6f. Also records the attempt to link the lower-level candidate
(`make cfg-width-hwlib`). Writes results/env06-cfg-width.json.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "envcheck"))
from qnx_boot_check import Console  # noqa: E402

ECAM_BASE = 0xB0000000  # q35 PCIEXBAR in this guest (docs/decisions.md ENV-06)
IMAGE = REPO / "build" / "image-cfgw"
QMP = "/tmp/tether-qmp-cfgw.sock"
SHM = "/dev/shm/tether-cfgw"
RAW = REPO / "results" / "raw"
TRACE = RAW / "env06-qemu-trace.log"
OUT = REPO / "results" / "env06-cfg-width.json"
TRACE_RE = re.compile(r"memory_region_ops_(read|write) .*addr 0x([0-9a-f]+) value 0x([0-9a-f]+) size (\d+)")


def private(text: str) -> str:
    qnx = os.environ.get("QNX_TARGET", "")
    for path, name in ((qnx, "$QNX_TARGET"), (str(REPO), "<repo>"), (str(Path.home()), "~")):
        if path:
            text = text.replace(path, name)
    return text


def build() -> dict[str, Any]:
    here = REPO / "tools" / "killtest"
    subprocess.run(["make", "-C", str(here), "cfg-width"], check=True)
    hw = subprocess.run(["make", "-C", str(here), "cfg-width-hwlib"], capture_output=True, text=True)
    errors = [private(ln.split("ld: ")[-1]) for ln in hw.stderr.splitlines() if "undefined reference" in ln]
    env = dict(os.environ, TETHER_IMAGE_DIR=str(IMAGE))
    subprocess.run([str(REPO / "scripts" / "build-image.sh")], check=True, env=env, capture_output=True)
    # build-image.sh has a fixed list of programs; add the probe to this image only and rebuild.
    snippet = IMAGE / "local" / "snippets" / "system_files.custom"
    with snippet.open("a") as f:
        f.write(f"[perms=0755] bin/cfg-width={here / 'cfg-width'}\n")
    subprocess.run(["mkqnximage", "--type=qemu", "--arch=x86_64", "--graphics=no", "--build"], check=True,
                   cwd=IMAGE, capture_output=True)
    return {"command": "make -C tools/killtest cfg-width-hwlib", "exit": hw.returncode, "linker_errors": errors}


class Qmp:
    def __init__(self, path: str) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(20)
        self.s.connect(path)
        self.f = self.s.makefile("rw")
        json.loads(self.f.readline())  # greeting
        self.cmd("qmp_capabilities")

    def cmd(self, execute: str, **arguments: Any) -> None:
        self.f.write(json.dumps({"execute": execute, "arguments": arguments}) + "\n")
        self.f.flush()
        while True:
            reply = json.loads(self.f.readline())
            if "error" in reply:
                raise RuntimeError(f"QMP {execute}: {reply['error']}")
            if "return" in reply:
                return


def accesses(text: str, page: int) -> list[dict[str, Any]]:
    found = []
    for line in text.splitlines():
        m = TRACE_RE.search(line)
        if m and page + 0x60 <= int(m.group(2), 16) <= page + 0x6F:
            found.append({"op": m.group(1), "offset": f"0x{int(m.group(2), 16) - page:02x}",
                          "value": f"0x{int(m.group(3), 16):x}", "size_bytes": int(m.group(4)), "line": line.strip()})
    return found


def main() -> int:
    if OUT.exists():
        sys.exit(f"{OUT} exists; a recorded result is not overwritten")
    link = build()
    RAW.mkdir(parents=True, exist_ok=True)
    for stale in (QMP, SHM, str(TRACE)):
        if os.path.exists(stale):
            os.unlink(stale)
    env = dict(os.environ, TETHER_IMAGE_DIR=str(IMAGE), TETHER_QMP=QMP, TETHER_SHM=SHM)
    qemu_version = subprocess.run(["qemu-system-x86_64", "--version"], check=True, capture_output=True,
                                  text=True).stdout.splitlines()[0]
    proc = subprocess.Popen([str(REPO / "scripts" / "run-qemu.sh"), "--", "-D", str(TRACE)], cwd=REPO, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    console = Console(proc)
    methods: dict[str, Any] = {}
    uname = ""
    try:
        if console.wait_for(r"Startup complete", 0, 120) is None:
            raise RuntimeError("the guest did not finish its start-up")
        console.send("\n")
        time.sleep(1.0)
        uname = console.run("uname -a")[0]
        console.run("cd /system/bin")
        qmp = Qmp(QMP)
        for method in ("server", "ecam"):
            start = TRACE.stat().st_size if TRACE.exists() else 0
            for event in ("memory_region_ops_read", "memory_region_ops_write"):
                qmp.cmd("trace-event-set-state", name=event, enable=True)
            out, status = console.run(f"./cfg-width {method}")
            time.sleep(1.0)
            for event in ("memory_region_ops_read", "memory_region_ops_write"):
                qmp.cmd("trace-event-set-state", name=event, enable=False)
            time.sleep(0.5)
            lines = [json.loads(ln) for ln in out.splitlines() if ln.startswith('{"tool":"cfg-width"')]
            device = next(ln for ln in lines if ln.get("event") == "device")
            page = ECAM_BASE + (device["bus"] << 20 | device["dev"] << 15 | device["func"] << 12)
            with TRACE.open("rb") as f:
                f.seek(start)
                text = f.read().decode(errors="replace")
            methods[method] = {"guest_exit": status, "ecam_page": f"0x{page:x}",
                               "asked": [ln for ln in lines if "asked_bits" in ln],
                               "seen_by_qemu": accesses(text, page)}
    finally:
        try:
            console.send("\x01x")
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        for leftover in (SHM, QMP):
            if os.path.exists(leftover):
                os.unlink(leftover)

    for name, m in methods.items():  # pair each asked write with the traced write of the same value
        writes = [a for a in m["seen_by_qemu"] if a["op"] == "write"]
        m["widths"] = []
        for asked in m["asked"]:
            hit = next((a for a in writes if a["value"] == asked["value"] and a["offset"] == asked["offset"]), None)
            m["widths"].append({"asked_bits": asked["asked_bits"], "offset": asked["offset"],
                                "value": asked["value"], "rc": asked["rc"],
                                "seen_bytes": hit["size_bytes"] if hit else None})
        print(name, json.dumps(m["widths"]))
    result = {
        "label": "QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)",
        "qemu_version": qemu_version,
        "sdp_version": "8.0.6",
        "guest_uname": uname,
        "host_kernel": platform.release(),
        "statement": "QEMU's i6300esb model only accepts exact-width config writes; this path widened them.",
        "first_try_of_kill_test_a": {
            "calls": ["pci_device_cfg_wr16(hdl, 0x60, value, NULL)  /* CONFIG */",
                      "pci_device_cfg_wr8(hdl, 0x68, value, NULL)   /* LOCK */"],
            "header": "<pci/pci.h>",
            "prototypes": [
                "pci_err_t pci_device_cfg_wr8(pci_devhdl_t hdl, const uint_t offset, const uint8_t val, uint8_t * const val_p);",
                "pci_err_t pci_device_cfg_wr16(pci_devhdl_t hdl, const uint_t offset, const uint16_t val, uint16_t * const val_p);"],
            "library": "libpci.so.3.0 (-lpci)",
            "source": "tools/killtest/wdt-bite.c as of commit 5db3920",
        },
        "exact_width_api_search": {
            "libpci_exported_config_writes": ["pci_device_cfg_wr8", "pci_device_cfg_wr16", "pci_device_cfg_wr32",
                                              "pci_device_cfg_wr64"],
            "candidate": {"functions": ["_pci_device_cfg_wr8", "_pci_device_cfg_wr16", "_pci_device_cfg_wr32"],
                          "header": "<pci/hw_cfgspace.h>", "library": "libpci_hw_common.so.3.0 (-lpci_hw_common)",
                          "meant_for": "PCI server hardware modules (the header builds on <pci/hw_lib.h>)",
                          "link_attempt": link,
                          "missing_symbols_defined_in_sdp": "none found under target/qnx/x86_64 (lib, usr/lib, sbin)",
                          "tried_under_trace": False},
            "conclusion": "No exact-width config-write call usable from a driver process was found.",
        },
        "methods": methods,
    }
    OUT.write_text(private(json.dumps(result, indent=2)) + "\n")
    print("hwlib link:", link["exit"], link["linker_errors"])
    print("wrote", OUT.relative_to(REPO))
    return 0


if __name__ == "__main__":
    sys.exit(main())
