#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Run the hands-on wrong-vs-right QNX 8.0 watchdog demo on QEMU + MuJoCo.

Leaves drivers/wdt-i6300esb and build/image untouched: builds a temporary private
QNX image in /tmp adding codelab/qnx-watchdog-never-fires/demo/wdt-lab, then runs
two apples-to-apples flights with --esc-stale-ms 0 (watchdog-only protection) and
the exact same lateral gust 80 ms before `seu-inject stall -d 4000`:

  1. wrong (`wdt-lab -m wrong -k 50`): pci_device_cfg_wr16/wr8 return PCI_ERR_OK,
     yet arrive as 4-byte writes in this setup. 0 QMP WATCHDOG events fire, and
     the frozen rotor torque flips the quadrotor upside-down into the floor.
  2. ecam  (`wdt-lab -m ecam -k 50`): exact uint16_t/uint8_t ECAM writes arm the
     i6300esb timer. ~1.0 s after the stall, QMP WATCHDOG triggers SafeDescent,
     landing the quadrotor upright while QEMU resets QNX; on reboot `wdt-lab -b`
     reads 0x1200 (WATCHDOG) and `flightctl` climbs back to (0, 0, 1.0) m.
"""
from __future__ import annotations

from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
for p in (REPO / "host/sim", REPO / "host/bridge", REPO / "host/qmp", REPO / "tools/campaign"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import abi  # noqa: E402
import plant as plant_mod  # noqa: E402
import qmp_watch  # noqa: E402
import run_campaign_qemu as rcq  # noqa: E402
import sim_bridge as sb_mod  # noqa: E402

LABEL = "QEMU/KVM nested in WSL2"
GUST_FORCE_N = (0.35, -0.18, 0.0)
GUST_DURATION_S = 0.35
GUST_LEAD_S = 0.080


def ensure_no_qemu() -> None:
    ps = subprocess.check_output(["ps", "-ef"], text=True)
    hits = [l for l in ps.splitlines() if "qemu-system-x86_64" in l]
    if hits:
        raise RuntimeError("Refusing to start QEMU while another QEMU job is running:\n" + "\n".join(hits))


def build_private_codelab_image(work_dir: Path) -> Path:
    """Build a private QNX QEMU image including wdt-lab without touching build/image."""
    wdt_lab = HERE / "wdt-lab"
    if not wdt_lab.is_file():
        subprocess.run(
            ["bash", "-c", "source ~/qnx800/qnxsdp-env.sh && make -C codelab/qnx-watchdog-never-fires/demo"],
            cwd=REPO,
            check=True,
        )
    img_dir = work_dir / "image"
    env = dict(os.environ, TETHER_IMAGE_DIR=str(img_dir))
    subprocess.run(["bash", str(REPO / "scripts/build-image.sh")], cwd=REPO, env=env, check=True,
                   stdout=subprocess.DEVNULL)
    snippet = img_dir / "local/snippets/system_files.custom"
    with snippet.open("a", encoding="utf-8") as fp:
        fp.write(f"[perms=0755] bin/wdt-lab={wdt_lab}\n")
    subprocess.run(
        ["bash", "-c", f"source ~/qnx800/qnxsdp-env.sh && cd '{img_dir}' && mkqnximage --type=qemu --arch=x86_64 --graphics=no --build"],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return img_dir


class SimRunner:
    """1 kHz realtime SimBridge thread with programmatic gust trigger and trajectory capture."""

    def __init__(self, shm_path: Path, qmp_path: Path, log_path: Path, traj_path: Path) -> None:
        self.shm_file, self.mm = sb_mod.open_shm_file(shm_path, abi.SHM_SIZE)
        self.br = abi.Bridge(self.mm)
        self.plant = plant_mod.QuadPlant()
        self.log_fp = log_path.open("w", encoding="utf-8")
        self.traj_fp = traj_path.open("w", encoding="utf-8")
        self.qmp_client = qmp_watch.QmpClient(qmp_watch.connect(f"unix:{qmp_path}", timeout=10.0))
        self.qmp_client.handshake(timeout=5.0)
        self.sb = sb_mod.SimBridge(
            plant=self.plant,
            bridge=self.br,
            qmp=self.qmp_client,
            fake_wdt_ms=0.0,
            stats_ms=100.0,
            log_file=self.log_fp,
            traj_file=self.traj_fp,
            record_traj_ms=4.0,
            print_modes=False,
            publish_every=2,
            esc_cmd_period_ns=2_000_000,
            esc_arm_gap_ns=6_000_000,
            esc_stale_ms=0.0,
        )
        self.sb.bridge.write_state(self.plant.state())
        self._stop = threading.Event()
        self._gust_req = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.max_tilt_deg = 0.0
        self.min_z_after_stall = 2.0
        self.stall_marked = False
        self._stopped = False

    def start(self) -> None:
        self._thread.start()

    def trigger_gust(self) -> None:
        self._gust_req.set()

    def mark_stall(self) -> None:
        self.stall_marked = True
        self.max_tilt_deg = self.plant.tilt_deg()
        self.min_z_after_stall = self.plant.state().pos[2]

    def _loop(self) -> None:
        dt_ns = 1_000_000
        next_ns = time.perf_counter_ns()
        while not self._stop.is_set():
            if self._gust_req.is_set():
                self._gust_req.clear()
                self.plant.schedule_push(GUST_FORCE_N, GUST_DURATION_S)
            self.sb.step()
            if self.stall_marked:
                t = self.plant.tilt_deg()
                z = self.plant.state().pos[2]
                if t > self.max_tilt_deg:
                    self.max_tilt_deg = t
                if z < self.min_z_after_stall:
                    self.min_z_after_stall = z
            next_ns += dt_ns
            now = time.perf_counter_ns()
            if now < next_ns:
                rem = next_ns - now
                if rem > 1_500_000:
                    time.sleep((rem - 1_200_000) / 1e9)
                while time.perf_counter_ns() < next_ns:
                    pass
            elif now - next_ns > 50_000_000:
                next_ns = now

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop.set()
        self._thread.join(timeout=3.0)
        self.log_fp.flush()
        self.traj_fp.flush()
        self.log_fp.close()
        self.traj_fp.close()
        self.qmp_client.close()


def wait_hover(sim: SimRunner, timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    hold_start: float | None = None
    while time.monotonic() < deadline:
        st = sim.plant.state()
        dist = math.dist(st.pos, (0.0, 0.0, 1.0))
        if sim.sb.esc.mode.value == "GUEST" and dist <= 0.08 and sim.plant.tilt_deg() < 4.0:
            if hold_start is None:
                hold_start = time.monotonic()
            elif time.monotonic() - hold_start >= 2.0:
                return
        else:
            hold_start = None
        time.sleep(0.05)
    raise TimeoutError(f"Quadrotor did not settle at (0,0,1) hover (mode={sim.sb.esc.mode.value}, pos={sim.plant.state().pos})")


def run_mode(mode: str, img_dir: Path, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"{mode}-log.jsonl"
    traj_path = out_dir / f"{mode}-traj.jsonl"

    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=f"tether-clab-{mode}-")))
        shm_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/dev/shm", prefix=f"tether-clab-{mode}-")))
        shm = shm_dir / "bridge"
        qmp = work / "qmp.sock"
        with shm.open("xb") as fp:
            fp.truncate(abi.SHM_SIZE)

        fresh = work / "image"
        rcq.kh.fcq.fresh_image(img_dir, fresh)
        env = dict(os.environ, TETHER_IMAGE_DIR=str(fresh), TETHER_QMP=str(qmp), TETHER_SHM=str(shm),
                   TETHER_SHM_SIZE="4M", TETHER_SMP="2")
        runner = str((REPO / "tools/campaign/run_campaign_qemu.py").resolve())
        proc = subprocess.Popen(
            [sys.executable, runner, "_vm", str(os.getpid())],
            cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0, start_new_session=True,
        )
        console = rcq.DeadlineConsole(proc)
        stack.callback(rcq.stop_process, proc, console)
        console.deadline = time.monotonic_ns() + 180 * 1_000_000_000
        if console.wait_for("Startup complete", 0, 120) is None:
            raise RuntimeError("QNX guest failed to boot")

        sim = SimRunner(shm, qmp, log_path, traj_path)
        sim.start()
        stack.callback(sim.stop)

        guest = rcq.kh.Kh(console, 120, str(shm), work, str(qmp))
        guest.shell_ready()
        guest.sh("cd /system/bin")
        guest.sh("./devp-ivshmem > /tmp/devp.out 2>&1 &")
        time.sleep(0.4)
        guest.sh("./flightctl > /tmp/fc.out 2>&1 &")

        wait_hover(sim, timeout_s=25.0)
        # Arm watchdog via wdt-lab in the requested mode ("wrong" or "ecam"), kicking every 50 ms
        guest.sh(f"./wdt-lab -m {mode} -k 50 > /tmp/wdt-lab.out 2>&1 &")
        time.sleep(0.5)
        armed_out, _ = guest.sh("cat /tmp/wdt-lab.out")
        armed_json = next((json.loads(l) for l in armed_out.splitlines() if l.strip().startswith("{")), {})

        # Hold clean hover for 1.5 s so the video clip starts from steady 1.0 m hover
        time.sleep(1.5)
        t_gust_ns = time.perf_counter_ns()
        sim.trigger_gust()
        time.sleep(GUST_LEAD_S)

        t_stall_cmd_ns = time.perf_counter_ns()
        sim.mark_stall()
        mark_reboot = console.size()
        console.send("./seu-inject stall -d 4000 -i 1 > /tmp/stall.out 2>&1 &\n")

        boot_cause_json: dict[str, Any] = {}
        rearmed_hover = False
        if mode == "wrong":
            # Wait 3.2 s: watchdog never fires, drone flips upside-down and hits the floor
            time.sleep(3.2)
        else:
            # Wait for VM reset + QNX reboot ("Startup complete")
            console.deadline = time.monotonic_ns() + 120 * 1_000_000_000
            if console.wait_for("Startup complete", mark_reboot, 90) is None:
                raise RuntimeError("QNX did not reboot after watchdog bite")
            guest.shell_ready()
            guest.sh("cd /system/bin")
            bc_out, _ = guest.sh("./wdt-lab -b")
            boot_cause_json = next((json.loads(l) for l in bc_out.splitlines() if l.strip().startswith("{")), {})
            guest.sh("./devp-ivshmem > /tmp/devp2.out 2>&1 &")
            time.sleep(0.4)
            guest.sh("./flightctl > /tmp/fc2.out 2>&1 &")
            wait_hover(sim, timeout_s=25.0)
            rearmed_hover = True
            time.sleep(1.5)

        sim.stop()

    # Summarize events from log_path
    events = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    qmp_wdt = [e for e in events if e.get("src") == "qmp" and e.get("event") == "WATCHDOG"]
    qmp_rst = [e for e in events if e.get("src") == "qmp" and e.get("event") == "RESET"]
    esc_modes = [e for e in events if e.get("src") == "esc" and e.get("event") == "MODE"]

    stall_to_bite_ms = None
    if qmp_wdt:
        stall_to_bite_ms = round((qmp_wdt[0]["t_mono_ns"] - t_stall_cmd_ns) / 1e6, 2)

    return {
        "mode": mode,
        "wdt_lab_armed": {k: v for k, v in armed_json.items() if k != "t_mono_ns"},
        "t_gust_mono_ns": t_gust_ns,
        "t_stall_cmd_mono_ns": t_stall_cmd_ns,
        "qmp_watchdog_count": len(qmp_wdt),
        "qmp_reset_count": len(qmp_rst),
        "stall_to_qmp_watchdog_ms_host": stall_to_bite_ms,
        "max_tilt_after_stall_deg": round(sim.max_tilt_deg, 1),
        "min_z_after_stall_m": round(sim.min_z_after_stall, 3),
        "flipped_over_60_deg": sim.max_tilt_deg > 60.0,
        "esc_transitions": [
            {"from": e["from"], "to": e["to"], "reason": e.get("reason"), "sim_time_ns": e["sim_time_ns"]}
            for e in esc_modes
        ],
        "boot_cause_after_reset": {k: v for k, v in boot_cause_json.items() if k != "t_mono_ns"} if boot_cause_json else None,
        "rearmed_and_returned_to_1m": rearmed_hover,
    }


def main() -> int:
    ensure_no_qemu()
    raw_dir = REPO / "results/raw/codelab-demo"
    raw_dir.mkdir(parents=True, exist_ok=True)
    versions = rcq.installed_versions("8.0.6")

    with tempfile.TemporaryDirectory(prefix="tether-clab-build-") as build_tmp:
        print("[1/3] Building private QNX image with wdt-lab...", flush=True)
        img_dir = build_private_codelab_image(Path(build_tmp))
        print("[2/3] Running WRONG mode (pci_device_cfg_wr16/wr8 -> stall -> drone crash)...", flush=True)
        wrong_res = run_mode("wrong", img_dir, raw_dir)
        print("  wrong:", json.dumps({k: v for k, v in wrong_res.items() if not k.startswith("t_")}))
        print("[3/3] Running ECAM mode (exact-width 16b/8b -> stall -> bite -> safe landing -> reboot 0x1200 -> 1.0 m)...", flush=True)
        ecam_res = run_mode("ecam", img_dir, raw_dir)
        print("  ecam:", json.dumps({k: v for k, v in ecam_res.items() if not k.startswith("t_")}))

    # Save timestamps locally in raw_dir for the GIF renderer, and clean privacy-safe summary in demo/
    (raw_dir / "timings.json").write_text(
        json.dumps({"wrong": wrong_res, "ecam": ecam_res}, indent=2) + "\n", encoding="utf-8"
    )

    public_summary = {
        "label": LABEL,
        "versions": versions,
        "setup": {
            "esc_stale_ms": 0.0,
            "watchdog_timeout_ms": 1000,
            "kick_period_ms": 50,
            "stall_command": "seu-inject stall -d 4000 -i 1",
            "gust_force_n": list(GUST_FORCE_N),
            "gust_duration_s": GUST_DURATION_S,
            "gust_lead_before_stall_s": GUST_LEAD_S,
        },
        "wrong_pci_cfg_wr": {k: v for k, v in wrong_res.items() if not k.startswith("t_")},
        "right_ecam_exact_width": {k: v for k, v in ecam_res.items() if not k.startswith("t_")},
    }
    out_json = HERE / "codelab-demo-result.json"
    out_json.write_text(json.dumps(public_summary, indent=2) + "\n", encoding="utf-8")
    print("Wrote", out_json)

    ok = (
        wrong_res["wdt_lab_armed"].get("cfg_wr16_rc") == 0
        and wrong_res["wdt_lab_armed"].get("cfg_wr8_rc") == 0
        and wrong_res["qmp_watchdog_count"] == 0
        and wrong_res["flipped_over_60_deg"] is True
        and ecam_res["qmp_watchdog_count"] == 1
        and ecam_res["flipped_over_60_deg"] is False
        and (ecam_res["boot_cause_after_reset"] or {}).get("boot_cause") == "WATCHDOG"
        and (ecam_res["boot_cause_after_reset"] or {}).get("reload_raw") == "0x1200"
        and ecam_res["rearmed_and_returned_to_1m"] is True
    )
    if not ok:
        raise RuntimeError("Codelab wrong-vs-right assertions failed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
