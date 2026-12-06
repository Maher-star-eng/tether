# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Closed-loop integration tests for SimBridge, EscModel, SafeDescent, QMP, and fake_flightctl.

Skips cleanly if mujoco cannot be imported or no host C compiler is found.
Run: python3 -m unittest discover -s host/sim -p "test_sim_bridge.py" -v
"""
from __future__ import annotations

import contextlib
import io
import json
import math
from pathlib import Path
import select
import socket
import struct
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
import urllib.request

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
_QMP_DIR = _HERE.parents[0] / "qmp"
for _p in (str(_HERE), str(_BRIDGE_DIR), str(_QMP_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import abi  # noqa: E402
import hover_c  # noqa: E402
import qmp_watch  # noqa: E402

try:
    import mujoco
except ImportError:
    mujoco = None  # type: ignore[assignment]

plant_mod: Any = None
safe_descent_mod: Any = None
sim_bridge_mod: Any = None
_CC: str | None = hover_c.find_compiler()
_TMP_DIR: tempfile.TemporaryDirectory[str] | None = None
_LIB_PATH: Path | None = None

QMP_GREETING = {
    "QMP": {
        "version": {"qemu": {"major": 8, "minor": 2, "micro": 2}},
        "capabilities": [],
    }
}
QMP_WATCHDOG_EVENT = {
    "event": "WATCHDOG",
    "data": {"action": "reset"},
    "timestamp": {"seconds": 1764000000, "microseconds": 250000},
}


def setUpModule() -> None:
    global plant_mod, safe_descent_mod, sim_bridge_mod, _TMP_DIR, _LIB_PATH
    if mujoco is None:
        raise unittest.SkipTest("mujoco cannot be imported")
    if _CC is None:
        raise unittest.SkipTest("no host C compiler found ($CC, cc, or gcc)")
    import plant as _plant_mod
    import safe_descent as _safe_descent_mod
    import sim_bridge as _sim_bridge_mod

    plant_mod = _plant_mod
    safe_descent_mod = _safe_descent_mod
    sim_bridge_mod = _sim_bridge_mod
    _TMP_DIR = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    _LIB_PATH = hover_c.build_lib(Path(_TMP_DIR.name), cc=_CC)


def tearDownModule() -> None:
    global _TMP_DIR, _LIB_PATH
    _LIB_PATH = None
    if _TMP_DIR is not None:
        _TMP_DIR.cleanup()
        _TMP_DIR = None


def _dist3(a: tuple[float, float, float] | list[float], b: tuple[float, float, float]) -> float:
    return math.sqrt(
        (float(a[0]) - b[0]) ** 2
        + (float(a[1]) - b[1]) ** 2
        + (float(a[2]) - b[2]) ** 2
    )


class SimBridgeTests(unittest.TestCase):
    def _new_bridge_env(
        self,
        *,
        fake_wdt_ms: float = 0.0,
        esc_stale_ms: float | None = None,
        qmp: qmp_watch.QmpClient | None = None,
        stats_ms: float = 100.0,
        traj_file: Any = None,
        record_traj_ms: float = 4.0,
    ) -> tuple[Any, abi.Bridge, Any, hover_c.HoverController]:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        sb_kwargs: dict[str, Any] = {
            "plant": plant,
            "bridge": br,
            "qmp": qmp,
            "fake_wdt_ms": fake_wdt_ms,
            "stats_ms": stats_ms,
            "traj_file": traj_file,
            "record_traj_ms": record_traj_ms,
            "lib_path": _LIB_PATH,
        }
        if esc_stale_ms is not None:
            sb_kwargs["esc_stale_ms"] = esc_stale_ms
        sb = sim_bridge_mod.SimBridge(**sb_kwargs)
        guest_ctl = hover_c.HoverController(_LIB_PATH, plant.params())
        return plant, br, sb, guest_ctl

    def test_1_inproc_guest_hover_10s(self) -> None:
        plant, br, sb, guest_ctl = self._new_bridge_env()
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt

        def guest(b: abi.Bridge) -> None:
            got = b.read_state()
            if got is None or got[1] == 0:
                return
            st, sseq = got
            u = guest_ctl.step(st, ref, 0.0, dt)
            b.write_cmd(
                abi.Cmd(
                    guest_mono_ns=time.perf_counter_ns(),
                    motor=u,
                    heartbeat=int(sseq // 2),
                )
            )

        try:
            m = sb.run(seconds=10.0, pace="none", guest=guest)
        finally:
            sb.close()
            br.release()

        final_err = _dist3(m["final_pos"], ref)
        print(
            f"  [sb 1 normal] final_err={final_err:.4f}m mode={m['esc_mode']} "
            f"age_max={m['cmd_age_frames']['max']} unsafe={m['unsafe_cmds']}"
        )
        self.assertLess(final_err, 0.05)
        self.assertEqual(m["unsafe_cmds"], 0)
        self.assertIsNotNone(m["cmd_age_frames"]["max"])
        self.assertLessEqual(m["cmd_age_frames"]["max"], 1)
        self.assertEqual(m["esc_mode"], "GUEST")

    def test_2_stall_fake_wdt_safe_descent_and_rearm(self) -> None:
        # Disable ESC's own staleness timeout (step 2) so this test exercises the
        # host fake-watchdog path (step 4, tier 3) during the 7 s stall (ESC-02/ESC-04).
        plant, br, sb, guest_ctl = self._new_bridge_env(
            fake_wdt_ms=300.0,
            esc_stale_ms=0.0,
        )
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        step_counter = 0
        was_stalled = False
        z_engage: float | None = None
        landed_motor_samples: list[tuple[float, float, float, float]] = []

        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        try:
            for step_idx in range(20_000):
                step_counter = step_idx
                stalled = 5_000 <= step_idx < 12_000
                if stalled:
                    was_stalled = True
                else:
                    if was_stalled:
                        guest_ctl.reset()
                        was_stalled = False
                    got = br.read_state()
                    if got is not None and got[1] > 0:
                        st, sseq = got
                        u = guest_ctl.step(st, ref, 0.0, dt)
                        br.write_cmd(
                            abi.Cmd(
                                guest_mono_ns=time.perf_counter_ns(),
                                motor=u,
                                heartbeat=int(sseq // 2),
                            )
                        )

                was_landed_before = str(sb.esc.mode) == "LANDED"
                motors_applied = sb.step()
                if z_engage is None and str(sb.esc.mode) == "SAFE":
                    z_engage = sb.safe.engage_z
                if was_landed_before and str(sb.esc.mode) == "LANDED":
                    landed_motor_samples.append(motors_applied)

            m = sb.metrics()
        finally:
            sb.close()
            br.release()

        self.assertEqual(step_counter, 19_999)
        mode_to_safe = [mc for mc in m["mode_changes"] if mc["to"] == "SAFE"]
        self.assertEqual(len(mode_to_safe), 1)
        safe_time_s = mode_to_safe[0]["sim_time_ns"] / 1e9
        self.assertAlmostEqual(safe_time_s, 5.3, delta=0.002)
        self.assertIsNotNone(z_engage)
        assert z_engage is not None

        wdt_events = [ev for ev in sb.events if ev.get("src") == "fake-wdt" and ev.get("event") == "WATCHDOG"]
        self.assertEqual(len(wdt_events), 1)
        self.assertEqual(wdt_events[0]["tier"], 3)

        td = m["touchdown"]
        self.assertIsNotNone(td)
        assert td is not None
        min_descent_dt = (
            safe_descent_mod.LEVEL_S
            + (z_engage - plant_mod.RESTING_HEIGHT) / safe_descent_mod.DESCENT_RATE
        )
        actual_descent_dt = td["sim_time_s"] - safe_time_s
        self.assertGreaterEqual(actual_descent_dt, min_descent_dt)
        self.assertLessEqual(actual_descent_dt, min_descent_dt + 1.5)
        self.assertLess(td["vz_mps"], 0.5)
        self.assertLess(td["tilt_deg"], 30.0)
        self.assertFalse(td["crashed"])

        self.assertGreater(len(landed_motor_samples), 500)
        self.assertTrue(all(u == (0.0, 0.0, 0.0, 0.0) for u in landed_motor_samples))

        rearm_events = [
            mc for mc in m["mode_changes"] if mc["from"] == "LANDED" and mc["to"] == "GUEST"
        ]
        self.assertEqual(len(rearm_events), 1)
        rearm_time_s = rearm_events[0]["sim_time_ns"] / 1e9
        self.assertGreaterEqual(rearm_time_s, 12.0)
        self.assertLessEqual(rearm_time_s, 12.3)

        final_z = m["final_pos"][2]
        print(
            f"  [sb 2 wdt_recovery] safe_t={safe_time_s:.3f}s td_vz={td['vz_mps']:.3f}m/s "
            f"rearm_t={rearm_time_s:.3f}s final_z={final_z:.4f}m"
        )
        self.assertLess(abs(final_z - 1.0), 0.05)
        self.assertEqual(m["esc_mode"], "GUEST")

    def test_3_nan_motors_50ms_at_5s(self) -> None:
        plant, br, sb, guest_ctl = self._new_bridge_env()
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        max_err_after_nan = 0.0
        modes_seen: set[str] = set()

        try:
            for step_idx in range(10_000):
                got = br.read_state()
                if got is not None and got[1] > 0:
                    st, sseq = got
                    if 5_000 <= step_idx < 5_050:
                        nan_v = float("nan")
                        u: tuple[float, float, float, float] = (nan_v, nan_v, nan_v, nan_v)
                    else:
                        u = guest_ctl.step(st, ref, 0.0, dt)
                    br.write_cmd(
                        abi.Cmd(
                            guest_mono_ns=time.perf_counter_ns(),
                            motor=u,
                            heartbeat=int(sseq // 2),
                        )
                    )
                sb.step()
                if step_idx >= 5_000:
                    modes_seen.add(str(sb.esc.mode))
                if step_idx >= 5_050:
                    max_err_after_nan = max(max_err_after_nan, _dist3(plant.state().pos, ref))

            m = sb.metrics()
        finally:
            sb.close()
            br.release()

        print(
            f"  [sb 3 nan_50ms] unsafe_cmds={m['unsafe_cmds']} "
            f"max_err_after={max_err_after_nan:.4f}m modes={sorted(modes_seen)}"
        )
        self.assertEqual(m["unsafe_cmds"], 50)
        self.assertLess(max_err_after_nan, 0.05)
        self.assertEqual(modes_seen, {"GUEST"})
        self.assertEqual(m["esc_mode"], "GUEST")

    def test_4_stall_1s_without_fake_wdt_holds_guest(self) -> None:
        # Disable ESC's own staleness timeout explicitly so this test verifies
        # hold-last GUEST behaviour when both fake-wdt and ESC staleness are off (ESC-04).
        plant, br, sb, guest_ctl = self._new_bridge_env(
            fake_wdt_ms=0.0,
            esc_stale_ms=0.0,
        )
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        call_idx = 0

        def guest(b: abi.Bridge) -> None:
            nonlocal call_idx
            idx = call_idx
            call_idx += 1
            if 5_000 <= idx < 6_000:
                return
            got = b.read_state()
            if got is None or got[1] == 0:
                return
            st, sseq = got
            u = guest_ctl.step(st, ref, 0.0, dt)
            b.write_cmd(
                abi.Cmd(
                    guest_mono_ns=time.perf_counter_ns(),
                    motor=u,
                    heartbeat=int(sseq // 2),
                )
            )

        try:
            m = sb.run(seconds=7.0, pace="none", guest=guest)
        finally:
            sb.close()
            br.release()

        print(
            f"  [sb 4 stall_no_wdt] mode={m['esc_mode']} missed={m['missed_frames']} "
            f"safe_entries={m['safe_entries']}"
        )
        self.assertEqual(m["esc_mode"], "GUEST")
        self.assertGreaterEqual(m["missed_frames"], 1_000)
        self.assertEqual(m["safe_entries"], 0)

    def test_5_guest_sets_safe_flag_tier_2(self) -> None:
        plant, br, sb, guest_ctl = self._new_bridge_env()
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        call_idx = 0

        def guest(b: abi.Bridge) -> None:
            nonlocal call_idx
            idx = call_idx
            call_idx += 1
            if idx == 500:
                b.set_flags(b.header()["flags"] | abi.FLAG_SAFE_STATE_REQ)
            got = b.read_state()
            if got is None or got[1] == 0:
                return
            st, sseq = got
            u = guest_ctl.step(st, ref, 0.0, dt)
            b.write_cmd(
                abi.Cmd(
                    guest_mono_ns=time.perf_counter_ns(),
                    motor=u,
                    heartbeat=int(sseq // 2),
                )
            )

        try:
            m = sb.run(seconds=1.0, pace="none", guest=guest)
        finally:
            sb.close()
            br.release()

        safe_mc = [mc for mc in m["mode_changes"] if mc["to"] == "SAFE"]
        self.assertEqual(len(safe_mc), 1)
        self.assertEqual(safe_mc[0]["tier"], 2)
        self.assertEqual(m["esc_mode"], "SAFE")
        print(f"  [sb 5 safe_flag] mode={m['esc_mode']} tier={safe_mc[0]['tier']}")

    def test_6_qmp_watchdog_triggers_safe_within_5_steps(self) -> None:
        ready = threading.Event()
        send_wd = threading.Event()
        sent_wd = threading.Event()
        done_srv = threading.Event()
        port_box: list[int] = []

        def _server() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port_box.append(srv.getsockname()[1])
            ready.set()
            conn, _ = srv.accept()
            f = conn.makefile("rb")
            conn.sendall((json.dumps(QMP_GREETING) + "\r\n").encode())
            _ = json.loads(f.readline())
            conn.sendall(b'{"return": {}}\r\n')
            send_wd.wait(5.0)
            conn.sendall((json.dumps(QMP_WATCHDOG_EVENT) + "\r\n").encode())
            sent_wd.set()
            done_srv.wait(5.0)
            f.close()
            conn.close()
            srv.close()

        srv_thread = threading.Thread(target=_server, daemon=True)
        srv_thread.start()
        ready.wait(5.0)

        qmp = qmp_watch.QmpClient(qmp_watch.connect(f"tcp:127.0.0.1:{port_box[0]}", timeout=5.0))
        qmp.handshake(timeout=5.0)
        plant, br, sb, guest_ctl = self._new_bridge_env(qmp=qmp)
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        steps_after_readable = 0
        try:
            # Arm ESC into GUEST first (100 steps).
            for _ in range(100):
                got = br.read_state()
                assert got is not None
                st, sseq = got
                u = guest_ctl.step(st, ref, 0.0, dt)
                br.write_cmd(abi.Cmd(guest_mono_ns=time.perf_counter_ns(), motor=u, heartbeat=sseq // 2))
                sb.step()
            self.assertEqual(str(sb.esc.mode), "GUEST")

            # Release WATCHDOG event on fake QMP server and wait until socket is readable.
            send_wd.set()
            sent_wd.wait(5.0)
            readable, _, _ = select.select([qmp._sock], [], [], 2.0)
            self.assertTrue(bool(readable), "QMP client socket never became readable")

            for step_num in range(1, 6):
                sb.step()
                if str(sb.esc.mode) == "SAFE":
                    steps_after_readable = step_num
                    break
        finally:
            done_srv.set()
            sb.close()
            qmp.close()
            br.release()
            srv_thread.join(5.0)

        qmp_wd = [
            ev for ev in sb.events if ev.get("src") == "qmp" and ev.get("event") == "WATCHDOG"
        ]
        print(
            f"  [sb 6 qmp_watchdog] steps_to_safe={steps_after_readable} "
            f"qmp_events={len(qmp_wd)}"
        )
        self.assertGreaterEqual(steps_after_readable, 1)
        self.assertLessEqual(steps_after_readable, 5)
        self.assertEqual(len(qmp_wd), 1)
        self.assertEqual(qmp_wd[0]["tier"], 3)

    def test_7_header_policy_preserves_valid_and_inits_bad_magic(self) -> None:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        br.init_header()
        br._host_seq.value = 84
        br._guest_seq.value = 46

        plant = plant_mod.QuadPlant()
        sb1 = sim_bridge_mod.SimBridge(plant=plant, bridge=br, lib_path=_LIB_PATH)
        try:
            h1 = br.header()
            self.assertEqual(h1["magic"], abi.MAGIC)
            self.assertEqual(h1["version"], abi.ABI_VERSION)
            self.assertEqual(h1["host_seq"], 84)
            self.assertEqual(h1["guest_seq"], 46)
        finally:
            sb1.close()

        # Corrupt magic -> SimBridge must call init_header().
        struct.pack_into("<I", buf, abi.OFF_HDR, 0xDEADBEEF)
        sb2 = sim_bridge_mod.SimBridge(plant=plant, bridge=br, lib_path=_LIB_PATH)
        try:
            h2 = br.header()
            self.assertEqual(h2["magic"], abi.MAGIC)
            self.assertEqual(h2["version"], abi.ABI_VERSION)
            self.assertEqual(h2["host_seq"], 0)
            self.assertEqual(h2["guest_seq"], 0)
        finally:
            sb2.close()
            br.release()
        print("  [sb 7 header_policy] valid counters preserved; bad magic re-initialized")

    def test_8_smoke_separate_process_fake_guest_realtime(self) -> None:
        assert _TMP_DIR is not None
        shm_path = Path(_TMP_DIR.name) / "smoke_shm.bin"
        json_path = Path(_TMP_DIR.name) / "smoke_metrics.json"
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = sim_bridge_mod.main(
                [
                    "--shm", str(shm_path),
                    "--seconds", "3",
                    "--pace", "realtime",
                    "--fake-guest",
                    "--json", str(json_path),
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        self.assertTrue(json_path.is_file())
        m = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(m["tool"], "sim_bridge.py")
        self.assertGreater(m["final_pos"][2], 0.5)
        self.assertGreater(m["fresh_cmds"], 100)
        self.assertEqual(m["esc_mode"], "GUEST")
        print(
            f"  [sb 8 separate_proc] z={m['final_pos'][2]:.3f}m "
            f"fresh_cmds={m['fresh_cmds']} overruns={m['host_overruns']}"
        )

    def test_9_safe_descent_on_ground_outputs_zero_and_lands_quickly(self) -> None:
        plant, br, sb, _ = self._new_bridge_env()
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        try:
            # Arm on the ground with sub-hover motors (0.3 -> 7.2 N < 9.81 N).
            for _ in range(60):
                got = br.read_state()
                assert got is not None
                _, sseq = got
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=time.perf_counter_ns(),
                        motor=(0.3, 0.3, 0.3, 0.3),
                        heartbeat=int(sseq // 2),
                    )
                )
                sb.step()

            self.assertEqual(str(sb.esc.mode), "GUEST")
            self.assertTrue(safe_descent_mod.quad_floor_contact(plant))

            # Trigger SAFE while still in contact with the ground.
            t_trigger = float(plant.data.time)
            sb.esc.trigger_safe(
                source="ground_trigger",
                fault_id="gnd-01",
                tier=3,
                sim_time_ns=plant.time_ns(),
            )

            max_z = 0.0
            landed_elapsed_s: float | None = None
            for step_idx in range(300):  # 0.3 s
                motors = sb.step()
                self.assertEqual(motors, (0.0, 0.0, 0.0, 0.0))
                self.assertEqual(tuple(float(c) for c in plant.data.ctrl), (0.0, 0.0, 0.0, 0.0))
                max_z = max(max_z, plant.state().pos[2])
                if landed_elapsed_s is None and str(sb.esc.mode) == "LANDED":
                    landed_elapsed_s = float(plant.data.time) - t_trigger
        finally:
            sb.close()
            br.release()

        self.assertLessEqual(max_z, plant_mod.RESTING_HEIGHT + 0.005)
        self.assertIsNotNone(landed_elapsed_s)
        assert landed_elapsed_s is not None
        self.assertLessEqual(landed_elapsed_s, 0.3)
        print(
            f"  [sb 9 safe_on_ground] max_z={max_z:.4f}m landed_in={landed_elapsed_s:.3f}s"
        )

    def test_10_crash_rule_inverted_contact_cuts_motors(self) -> None:
        plant, br, sb, _ = self._new_bridge_env()
        try:
            # Arm ESC first so trigger_safe transitions GUEST -> SAFE.
            if br.header()["host_seq"] == 0:
                br.write_state(plant.state())
            for _ in range(55):
                got = br.read_state()
                assert got is not None
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=time.perf_counter_ns(),
                        motor=(0.0, 0.0, 0.0, 0.0),
                        heartbeat=int(got[1] // 2),
                    )
                )
                sb.step()
            self.assertEqual(str(sb.esc.mode), "GUEST")

            # Place quad at z = 0.3 m rolled 175 deg so it impacts the floor inverted (> 60 deg).
            plant.reset(pos=(0.0, 0.0, 0.3))
            roll = math.radians(175.0)
            qpos = plant.data.joint("root").qpos
            qpos[3] = math.cos(0.5 * roll)
            qpos[4] = math.sin(0.5 * roll)
            qpos[5] = 0.0
            qpos[6] = 0.0
            mujoco.mj_forward(plant.model, plant.data)
            self.assertFalse(safe_descent_mod.quad_floor_contact(plant))

            sb.esc.trigger_safe(
                source="inverted_drop",
                fault_id="crash-01",
                tier=3,
                sim_time_ns=plant.time_ns(),
            )

            crash_step: int | None = None
            post_crash_motors: list[tuple[float, float, float, float]] = []
            for step_idx in range(3_000):  # up to 3 s
                motors = sb.step()
                if crash_step is not None:
                    post_crash_motors.append(motors)
                    self.assertEqual(
                        safe_descent_mod.ZERO_MOTORS,
                        sb.safe.compute_motors(plant.state(), plant.dt),
                    )
                elif (
                    safe_descent_mod.quad_floor_contact(plant)
                    and plant.tilt_deg() > safe_descent_mod.CRASH_TILT_DEG
                ):
                    crash_step = step_idx

            self.assertIsNotNone(crash_step)
            self.assertTrue(sb.safe.crashed)
            self.assertTrue(sb.safe.landed)
            self.assertEqual(str(sb.esc.mode), "LANDED")
            td = sb.safe.touchdown
            self.assertIsNotNone(td)
            assert td is not None
            self.assertTrue(td["crashed"])
            self.assertGreater(len(post_crash_motors), 100)
            self.assertTrue(all(u == (0.0, 0.0, 0.0, 0.0) for u in post_crash_motors))
            print(
                f"  [sb 10 crash_rule] crash_step={crash_step} "
                f"td_tilt={td['tilt_deg']:.1f}deg post_steps_zero={len(post_crash_motors)}"
            )
        finally:
            sb.close()
            br.release()

    def test_11_stats_events_and_interarrival_hist(self) -> None:
        # Part A: 1.0 s in-process run with stats_ms = 100 produces 10 STATS events (+-1),
        # monotonic counters, and sum(interarrival_hist.counts) == fresh_cmds - 1 within 1.
        plant, br, sb, guest_ctl = self._new_bridge_env(stats_ms=100.0)
        ref = (0.0, 0.0, 1.0)
        dt = plant.dt
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        guest_mono = 1_000_000_000
        try:
            for step_idx in range(1_000):
                got = br.read_state()
                assert got is not None
                st, sseq = got
                u = guest_ctl.step(st, ref, 0.0, dt)
                # Deterministic ~1000 us inter-arrival with small jitter across bins.
                jitter_ns = ((step_idx % 7) - 3) * 25_000
                guest_mono += 1_000_000 + jitter_ns
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=guest_mono,
                        motor=u,
                        heartbeat=int(sseq // 2),
                    )
                )
                sb.step()

            stats_1s = [ev for ev in sb.events if ev.get("event") == "STATS"]
            self.assertGreaterEqual(len(stats_1s), 9)
            self.assertLessEqual(len(stats_1s), 11)

            prev_ev: dict[str, Any] | None = None
            for ev in stats_1s:
                # Must serialize cleanly as strict JSON (no Infinity/NaN).
                roundtrip = json.loads(json.dumps(ev, allow_nan=False))
                self.assertEqual(roundtrip["src"], "sim-bridge")
                hist = ev["interarrival_hist"]
                self.assertEqual(len(hist["edges"]), 12)
                self.assertEqual(len(hist["counts"]), 11)
                expected_intervals = max(0, int(ev["fresh_cmds"]) - 1)
                self.assertLessEqual(abs(sum(hist["counts"]) - expected_intervals), 1)

                if prev_ev is not None:
                    for cnt_key in (
                        "fresh_cmds",
                        "missed_frames",
                        "unsafe_cmds",
                        "safe_entries",
                        "rearms",
                        "host_overruns",
                    ):
                        self.assertGreaterEqual(ev[cnt_key], prev_ev[cnt_key])
                    for b_prev, b_cur in zip(
                        prev_ev["interarrival_hist"]["counts"], hist["counts"], strict=True
                    ):
                        self.assertGreaterEqual(b_cur, b_prev)
                prev_ev = ev
        finally:
            sb.close()
            br.release()

        # Part B: SAFE -> LANDED verifies motors_applied equals SafeDescent output in SAFE
        # (not the stale guest command in shm) and [0, 0, 0, 0] in LANDED.
        plant2, br2, sb2, guest_ctl2 = self._new_bridge_env(stats_ms=100.0)
        if br2.header()["host_seq"] == 0:
            br2.write_state(plant2.state())

        safe_step_applied: dict[int, list[float]] = {}
        try:
            # Fly up for 2.5 s so drone is airborne (~0.9 m).
            for step_idx in range(2_500):
                got = br2.read_state()
                assert got is not None
                st, sseq = got
                u = guest_ctl2.step(st, ref, 0.0, dt)
                br2.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=(step_idx + 1) * 1_000_000,
                        motor=u,
                        heartbeat=int(sseq // 2),
                    )
                )
                sb2.step()
            self.assertGreater(plant2.state().pos[2], 0.5)

            # Write a distinctive guest command in shm, then trigger SAFE and stall the guest.
            got_pre = br2.read_state()
            assert got_pre is not None
            stale_guest_motor = [0.88, 0.12, 0.88, 0.12]
            br2.write_cmd(
                abi.Cmd(
                    guest_mono_ns=2_501_000_000,
                    motor=(0.88, 0.12, 0.88, 0.12),
                    heartbeat=int(got_pre[1] // 2),
                )
            )
            sb2.esc.trigger_safe(
                source="stats_test",
                fault_id="st-01",
                tier=3,
                sim_time_ns=plant2.time_ns(),
            )

            for _ in range(5_000):  # 5.0 s: enough to descend, land, and sit in LANDED
                u_applied = sb2.step()
                if str(sb2.esc.mode) == "SAFE":
                    safe_step_applied[plant2.time_ns()] = [float(x) for x in u_applied]

            stats_2 = [ev for ev in sb2.events if ev.get("event") == "STATS"]
            safe_stats = [ev for ev in stats_2 if ev["mode"] == "SAFE"]
            landed_stats = [ev for ev in stats_2 if ev["mode"] == "LANDED"]
            self.assertGreaterEqual(len(safe_stats), 5)
            self.assertGreaterEqual(len(landed_stats), 3)

            for ev in safe_stats:
                expected_u = safe_step_applied[int(ev["sim_time_ns"])]
                self.assertEqual(ev["motors_applied"], expected_u)
                self.assertNotEqual(ev["motors_applied"], stale_guest_motor)
            for ev in landed_stats:
                self.assertEqual(ev["motors_applied"], [0.0, 0.0, 0.0, 0.0])

            print(
                f"  [sb 11 stats] 1s_count={len(stats_1s)} "
                f"safe_stats={len(safe_stats)} landed_stats={len(landed_stats)}"
            )
        finally:
            sb2.close()
            br2.release()

    def test_12_smoke_dashboard_subprocess(self) -> None:
        assert _TMP_DIR is not None
        shm_path = Path(_TMP_DIR.name) / "dash_smoke_shm.bin"
        log_path = Path(_TMP_DIR.name) / "dash_smoke.jsonl"
        json_path = Path(_TMP_DIR.name) / "dash_smoke_metrics.json"

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])

        stop_poll = threading.Event()
        observed_guest_snap: dict[str, Any] = {}
        # Diagnostics for the rare failure of this test (docs/decisions.md TEST-01).
        diag: dict[str, Any] = {
            "polls": 0, "http_ok": 0, "first_ok_s": None, "last_mode": None,
            "last_trace_len": None, "modes_seen": [], "last_error": None,
        }
        t_poll0 = time.perf_counter()

        def _poll_snapshot() -> None:
            url = f"http://127.0.0.1:{port}/api/snapshot"
            while not stop_poll.is_set():
                diag["polls"] += 1
                try:
                    with urllib.request.urlopen(url, timeout=0.4) as resp:
                        if resp.status == 200:
                            snap = json.loads(resp.read().decode("utf-8"))
                            diag["http_ok"] += 1
                            if diag["first_ok_s"] is None:
                                diag["first_ok_s"] = round(time.perf_counter() - t_poll0, 3)
                            mode = snap.get("derived", {}).get("mode")
                            diag["last_mode"] = mode
                            diag["last_trace_len"] = len(snap.get("trace", []))
                            if mode not in diag["modes_seen"]:
                                diag["modes_seen"].append(mode)
                            if (
                                mode == "GUEST"
                                and len(snap.get("trace", [])) > 0
                            ):
                                observed_guest_snap.update(snap)
                                return
                except Exception as exc:  # noqa: BLE001 - recorded for the failure message
                    diag["last_error"] = f"{type(exc).__name__}: {exc}"
                stop_poll.wait(0.05)

        poller = threading.Thread(target=_poll_snapshot, daemon=True)
        poller.start()
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = sim_bridge_mod.main(
                    [
                        "--shm", str(shm_path),
                        "--log", str(log_path),
                        # 6 s, not 3: under full-suite load the dashboard process can take
                        # >3 s to start and deliver its first GUEST snapshot (seen once).
                        "--seconds", "6",
                        "--pace", "realtime",
                        "--fake-guest",
                        "--dashboard", str(port),
                        "--json", str(json_path),
                    ]
                )
        finally:
            stop_poll.set()
            poller.join(timeout=2.0)

        self.assertEqual(rc, 0, err_buf.getvalue())
        if observed_guest_snap.get("derived", {}).get("mode") != "GUEST":
            diag["run_s"] = round(time.perf_counter() - t_poll0, 3)
            try:
                m = json.loads(json_path.read_text(encoding="utf-8"))
                diag["sim_mode_changes"] = [
                    (c.get("to"), c.get("sim_time_ns")) for c in m.get("mode_changes", [])
                ]
                diag["sim_esc_mode"] = m.get("esc_mode")
                diag["sim_host_overruns"] = m.get("host_overruns")
            except (OSError, ValueError) as exc:
                diag["sim_metrics_error"] = repr(exc)
            try:
                lines = log_path.read_text(encoding="utf-8").splitlines()
                counts: dict[str, int] = {}
                for ln in lines:
                    ev = json.loads(ln).get("event", "?")
                    counts[ev] = counts.get(ev, 0) + 1
                diag["log_event_counts"] = counts
            except (OSError, ValueError) as exc:
                diag["log_error"] = repr(exc)
            diag["sim_stderr_tail"] = err_buf.getvalue()[-800:]
        self.assertEqual(
            observed_guest_snap.get("derived", {}).get("mode"), "GUEST", json.dumps(diag)
        )
        self.assertGreater(len(observed_guest_snap.get("trace", [])), 0)

        # Verify the dashboard subprocess is terminated and the port is closed after exit.
        still_open = True
        for _ in range(20):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                    still_open = True
            except OSError:
                still_open = False
                break
            time.sleep(0.05)
        self.assertFalse(still_open, f"dashboard port {port} still accepting connections after exit")
        print(
            f"  [sb 12 dash_smoke] port={port} "
            f"trace_samples={len(observed_guest_snap.get('trace', []))} closed_after_exit=True"
        )

    def test_13_record_traj_every_4ms_monotonic_and_exact_qpos(self) -> None:
        traj_buf = io.StringIO()
        plant, br, sb, guest_ctl = self._new_bridge_env(
            traj_file=traj_buf,
            record_traj_ms=4.0,
        )
        ref = (0.2, -0.1, 1.0)
        dt = plant.dt
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        qpos_by_sim_ns: dict[int, list[float]] = {}
        try:
            for step_idx in range(1_200):  # 1.2 s -> 300 trajectory samples
                got = br.read_state()
                assert got is not None
                st, sseq = got
                u = guest_ctl.step(st, ref, 0.25, dt)
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=(step_idx + 1) * 1_000_000,
                        motor=u,
                        heartbeat=int(sseq // 2),
                    )
                )
                sb.step()
                qpos_by_sim_ns[plant.time_ns()] = [
                    float(plant.data.joint("root").qpos[i]) for i in range(7)
                ]
        finally:
            sb.close()
            br.release()

        rows = [json.loads(line) for line in traj_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(rows), 300)
        self.assertGreater(rows[-1]["qpos"][2], 0.3)

        prev_sim_ns: int | None = None
        prev_mono_ns: int | None = None
        for row in rows:
            sim_ns = int(row["sim_time_ns"])
            mono_ns = int(row["t_mono_ns"])
            self.assertIn(sim_ns, qpos_by_sim_ns)
            self.assertEqual(row["qpos"], qpos_by_sim_ns[sim_ns])
            self.assertEqual(len(row["motors_applied"]), 4)
            self.assertIn(row["mode"], ("DISARMED", "GUEST", "SAFE", "LANDED"))

            if prev_sim_ns is not None:
                dt_ns = sim_ns - prev_sim_ns
                self.assertGreaterEqual(dt_ns, 3_000_000)
                self.assertLessEqual(dt_ns, 5_000_000)
            if prev_mono_ns is not None:
                self.assertGreaterEqual(mono_ns, prev_mono_ns)
            prev_sim_ns = sim_ns
            prev_mono_ns = mono_ns

        # Also verify CLI --record-traj flushes < 250 lines cleanly on exit with --pace none.
        assert _TMP_DIR is not None
        cli_shm = Path(_TMP_DIR.name) / "traj_cli_shm.bin"
        cli_traj = Path(_TMP_DIR.name) / "traj_cli.jsonl"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = sim_bridge_mod.main(
                [
                    "--shm", str(cli_shm),
                    "--seconds", "0.2",
                    "--pace", "none",
                    "--record-traj", str(cli_traj),
                ]
            )
        self.assertEqual(rc, 0)
        cli_rows = [json.loads(ln) for ln in cli_traj.read_text(encoding="utf-8").splitlines() if ln]
        self.assertEqual(len(cli_rows), 50)
        print(f"  [sb 13 record_traj] inproc_rows={len(rows)} cli_rows={len(cli_rows)}")

    def test_13b_step_trace_rows_match_the_esc_counters(self) -> None:
        """--step-trace: one row per host step, fresh/missed columns add up to the ESC's own counters."""
        from array import array

        assert _LIB_PATH is not None and _TMP_DIR is not None
        trace_path = Path(_TMP_DIR.name) / "step-trace.bin"
        plant = plant_mod.QuadPlant()
        br = abi.Bridge(bytearray(abi.SHM_MIN))
        sb = sim_bridge_mod.SimBridge(
            plant=plant, bridge=br, publish_every=2, esc_cmd_period_ns=2_000_000,
            esc_arm_gap_ns=6_000_000, lib_path=_LIB_PATH, step_trace_path=trace_path,
        )
        guest_ctl = hover_c.HoverController(_LIB_PATH, plant.params())
        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())
        try:
            for i in range(400):
                got = br.read_state()
                assert got is not None
                st, sseq = got
                if i % 2 == 0 and not 200 <= i < 205:  # a command on every second step, one long gap
                    u = guest_ctl.step(st, (0.0, 0.0, 1.0), 0.0, plant.dt * 2)
                    br.write_cmd(abi.Cmd(guest_mono_ns=(i + 1) * 1_000_000, motor=u, heartbeat=int(sseq // 2)))
                sb.step()
        finally:
            sb.close()
            br.release()

        head, _, body = trace_path.read_bytes().partition(b"\n")
        meta = json.loads(head)
        values: array[int] = array("q")
        values.frombytes(body)
        cols = meta["columns"]
        self.assertEqual(cols, list(sim_bridge_mod.STEP_TRACE_COLUMNS))
        self.assertEqual(meta["rows"], 400)
        self.assertEqual(len(values), 400 * len(cols))
        col = {name: values[k::len(cols)] for k, name in enumerate(cols)}
        self.assertEqual(list(col["step"]), list(range(400)))
        self.assertEqual(sum(col["fresh"]), sb.esc.fresh_cmds)
        self.assertEqual(sum(col["missed"]), sb.esc.missed_frames)
        self.assertEqual(sb.esc.missed_frames, 6)  # steps 200..205: command 2 ms to 7 ms old
        self.assertEqual(max(v for v, m in zip(col["stale_ns"], col["missed"]) if m), 7_000_000)
        self.assertEqual(col["mode"][-1], 1)  # GUEST
        self.assertEqual(col["mode"][0], 0)  # DISARMED
        self.assertTrue(all(b >= a for a, b in zip(col["t_host_start_ns"], col["t_host_start_ns"][1:])))
        self.assertTrue(all(e >= s for s, e in zip(col["t_host_start_ns"], col["t_host_end_ns"])))
        no_trace = sim_bridge_mod.SimBridge(plant=plant_mod.QuadPlant(), bridge=abi.Bridge(bytearray(abi.SHM_MIN)),
                                            lib_path=_LIB_PATH)
        self.assertIsNone(no_trace._trace)  # off by default: no trace, no extra work in step()
        no_trace.close()
        no_trace.bridge.release()
        print(f"  [sb 13b step_trace] rows={meta['rows']} fresh={sum(col['fresh'])} missed={sum(col['missed'])}")

    def test_14_publish_every_rate_and_validation(self) -> None:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        try:
            with self.assertRaises(ValueError):
                sim_bridge_mod.SimBridge(
                    plant=plant, bridge=br, publish_every=0, lib_path=_LIB_PATH
                )
            with self.assertRaises(ValueError):
                sim_bridge_mod.SimBridge(
                    plant=plant, bridge=br, publish_every=-1, lib_path=_LIB_PATH
                )

            sb = sim_bridge_mod.SimBridge(
                plant=plant,
                bridge=br,
                publish_every=2,
                esc_cmd_period_ns=2_000_000,
                esc_arm_gap_ns=6_000_000,
                lib_path=_LIB_PATH,
            )
            try:
                expected_seqs = [0, 2, 2, 4, 4, 6]
                for want_seq in expected_seqs:
                    sb.step()
                    self.assertEqual(br.header()["host_seq"], want_seq)
                m = sb.metrics()
                self.assertEqual(m["publish_every"], 2)
                self.assertEqual(m["publish_hz"], 500.0)
            finally:
                sb.close()
        finally:
            br.release()

    def test_15_hover_500hz_on_new_frame_end_to_end(self) -> None:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        sb = sim_bridge_mod.SimBridge(
            plant=plant,
            bridge=br,
            publish_every=2,
            esc_cmd_period_ns=2_000_000,
            esc_arm_gap_ns=6_000_000,
            lib_path=_LIB_PATH,
        )
        guest_ctl = hover_c.HoverController(_LIB_PATH, plant.params())
        ref = (0.0, 0.0, 1.0)
        default_dt = plant.dt
        last_host_seq: int | None = None
        prev_sim_ns: int | None = None

        def guest(b: abi.Bridge) -> None:
            nonlocal last_host_seq, prev_sim_ns
            got = b.read_state()
            if got is None or got[1] == 0:
                return
            st, sseq = got
            if sseq == last_host_seq:
                return
            if prev_sim_ns is not None:
                dt_s = (st.sim_time_ns - prev_sim_ns) / 1e9
                step_dt = dt_s if 0.0 < dt_s <= 0.05 else default_dt
            else:
                step_dt = default_dt
            last_host_seq = sseq
            prev_sim_ns = st.sim_time_ns
            u = guest_ctl.step(st, ref, 0.0, step_dt)
            b.write_cmd(
                abi.Cmd(
                    guest_mono_ns=time.perf_counter_ns(),
                    motor=u,
                    heartbeat=int(sseq // 2),
                )
            )

        try:
            m = sb.run(seconds=10.0, pace="none", guest=guest)
        finally:
            sb.close()
            br.release()

        final_err = _dist3(m["final_pos"], ref)
        print(
            f"  [sb 15 hover_500hz] final_err={final_err:.4f}m mode={m['esc_mode']} "
            f"missed={m['missed_frames']} age_max={m['cmd_age_frames']['max']}"
        )
        self.assertLess(final_err, 0.05)
        self.assertEqual(m["unsafe_cmds"], 0)
        self.assertIsNotNone(m["cmd_age_frames"]["max"])
        self.assertLessEqual(m["cmd_age_frames"]["max"], 1)
        self.assertEqual(m["esc_mode"], "GUEST")
        self.assertEqual(m["missed_frames"], 0)
        self.assertEqual(m["publish_every"], 2)
        self.assertEqual(m["publish_hz"], 500.0)

    def test_16_evring_drain_clocks_overwrite_bad_json_and_resync(self) -> None:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        sb = sim_bridge_mod.SimBridge(
            plant=plant,
            bridge=br,
            stats_ms=0.0,
            lib_path=_LIB_PATH,
        )
        try:
            # 1. Valid JSON event with spoofed via/sim_time_ns/t_mono_ns and sync.guest_mono_ns == 0.
            guest_stamp = 123_456_789
            payload = json.dumps(
                {
                    "t_mono_ns": guest_stamp,
                    "src": "flightctl",
                    "event": "START",
                    "fault_id": "f-1",
                    "tier": 1,
                    "via": "spoofed",
                    "sim_time_ns": 999_999,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            self.assertTrue(br.write_event(payload))

            t_before = sim_bridge_mod.clock_ns()
            sb.step()
            t_after = sim_bridge_mod.clock_ns()

            ev1 = next(e for e in sb.events if e.get("event") == "START")
            self.assertEqual(ev1["via"], "evring")
            self.assertEqual(ev1["src"], "flightctl")
            self.assertEqual(ev1["t_guest_ns"], guest_stamp)
            self.assertGreaterEqual(ev1["t_mono_ns"], t_before)
            self.assertLessEqual(ev1["t_mono_ns"], t_after)
            self.assertEqual(ev1["sim_time_ns"], 0)
            self.assertEqual(ev1["fault_id"], "f-1")
            self.assertEqual(ev1["tier"], 1)
            self.assertIsNone(ev1["t_guest_host_ns"])

            # 2. Valid JSON with sync.guest_mono_ns set within 1 s -> t_guest_host_ns converted.
            g_sync = 5_000_000_000
            struct.pack_into(
                "<Q", buf, abi.OFF_SYNC + abi.SYNC_OFFSETS["guest_mono_ns"], g_sync
            )
            delta_ns = -2_000_000
            payload2 = json.dumps(
                {"t_mono_ns": g_sync + delta_ns, "event": "SYNCED"},
                separators=(",", ":"),
            ).encode("utf-8")
            self.assertTrue(br.write_event(payload2))

            t_before2 = sim_bridge_mod.clock_ns()
            sb.step()
            t_after2 = sim_bridge_mod.clock_ns()

            ev2 = next(e for e in sb.events if e.get("event") == "SYNCED")
            self.assertEqual(ev2["src"], "guest")
            self.assertIsNone(ev2["fault_id"])
            self.assertIsNone(ev2["tier"])
            self.assertIsNotNone(ev2["t_guest_host_ns"])
            assert ev2["t_guest_host_ns"] is not None
            self.assertGreaterEqual(ev2["t_guest_host_ns"], t_before2 + delta_ns)
            self.assertLessEqual(ev2["t_guest_host_ns"], t_after2 + delta_ns)

            # 3. Non-JSON text becomes GUEST_TEXT and increments evring_bad_json.
            self.assertTrue(br.write_event(b"plain guest panic line"))
            sb.step()
            ev3 = next(e for e in sb.events if e.get("event") == "GUEST_TEXT")
            self.assertEqual(ev3["text"], "plain guest panic line")
            self.assertEqual(ev3["via"], "evring")
            self.assertEqual(ev3["src"], "guest")
            self.assertEqual(sb.evring_bad_json, 1)

            # 4. Corrupt ring (head - tail > EVRING_SIZE) counts resync and logs EVRING_RESYNC.
            struct.pack_into("<II", buf, abi.OFF_EVRING, 500 + abi.EVRING_SIZE + 10, 500)
            sb.step()
            resync_evs = [e for e in sb.events if e.get("event") == "EVRING_RESYNC"]
            self.assertEqual(len(resync_evs), 1)
            self.assertEqual(resync_evs[0]["src"], "sim-bridge")
            self.assertIsNone(resync_evs[0]["fault_id"])
            self.assertIsNone(resync_evs[0]["tier"])
            self.assertEqual(resync_evs[0]["skipped_bytes"], 0)
            self.assertEqual(sb.evring_resyncs, 1)

            m = sb.metrics()
            self.assertEqual(m["evring_records"], 3)
            self.assertEqual(m["evring_bad_json"], 1)
            self.assertEqual(m["evring_resyncs"], 1)
        finally:
            sb.close()
            br.release()

    def test_17_evring_sync_conversion_window(self) -> None:
        """t_guest_host_ns is converted only within 1 s of the sync sample (CLOCK-01)."""
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        sb = sim_bridge_mod.SimBridge(
            plant=plant_mod.QuadPlant(), bridge=br, stats_ms=0.0, lib_path=_LIB_PATH
        )
        try:
            g_sync = 50_000_000_000
            struct.pack_into("<Q", buf, abi.OFF_SYNC + abi.SYNC_OFFSETS["guest_mono_ns"], g_sync)
            cases = {
                "AT_PLUS_1S": g_sync + 1_000_000_000,      # exactly 1 s: converted
                "AT_MINUS_1S": g_sync - 1_000_000_000,     # exactly -1 s: converted
                "PAST_PLUS_1S": g_sync + 1_000_000_001,    # just over: not converted
                "PAST_MINUS_1S": g_sync - 1_000_000_001,   # just under: not converted
                "OTHER_BOOT": 3_000_000_000,               # e.g. stamped before a reboot
            }
            for name, t_guest in cases.items():
                self.assertTrue(
                    br.write_event(
                        json.dumps({"t_mono_ns": t_guest, "event": name}).encode("utf-8")
                    )
                )
            t_before = sim_bridge_mod.clock_ns()
            sb.step()
            t_after = sim_bridge_mod.clock_ns()
            got = {e["event"]: e for e in sb.events if e.get("via") == "evring"}
            for name in ("AT_PLUS_1S", "AT_MINUS_1S"):
                conv = got[name]["t_guest_host_ns"]
                self.assertIsNotNone(conv, name)
                assert conv is not None
                offset = cases[name] - g_sync
                self.assertGreaterEqual(conv, t_before + offset, name)
                self.assertLessEqual(conv, t_after + offset, name)
            for name in ("PAST_PLUS_1S", "PAST_MINUS_1S", "OTHER_BOOT"):
                self.assertIsNone(got[name]["t_guest_host_ns"], name)
                self.assertEqual(got[name]["t_guest_ns"], cases[name], name)
        finally:
            sb.close()
            br.release()

    def test_18_cli_500hz_fake_guest_on_new_frame_arms_and_logs_start(self) -> None:
        """--publish-every 2 with the real fake guest (--on-new-frame --emit-events) end to end."""
        assert _TMP_DIR is not None
        shm_path = Path(_TMP_DIR.name) / "cli500_shm.bin"
        log_path = Path(_TMP_DIR.name) / "cli500.jsonl"
        json_path = Path(_TMP_DIR.name) / "cli500_metrics.json"
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = sim_bridge_mod.main(
                [
                    "--shm", str(shm_path),
                    "--log", str(log_path),
                    "--seconds", "6",
                    "--pace", "realtime",
                    "--publish-every", "2",
                    "--fake-guest",
                    "--guest-args", "--on-new-frame --emit-events",
                    "--json", str(json_path),
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        m = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(m["publish_every"], 2)
        self.assertEqual(m["publish_hz"], 500.0)
        self.assertEqual(m["esc_cmd_period_ms"], 2.0)
        self.assertEqual(m["esc_arm_gap_ms"], 6.0)  # CLI default: 3 command periods
        armed = [c for c in m["mode_changes"] if c.get("reason") == "armed_fresh_cmds"]
        self.assertEqual(len(armed), 1, json.dumps(m["mode_changes"]))
        events = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
        starts = [e for e in events if e.get("event") == "START" and e.get("via") == "evring"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["src"], "fake-flightctl")
        self.assertIsInstance(starts[0]["t_guest_ns"], int)
        # The fake guest answers each frame once, so commands arrive at about 500 per second.
        self.assertGreater(m["fresh_cmds"], 0)
        self.assertLess(m["fresh_cmds"], m["steps"] * 0.6)

    def test_19_esc_stale_ms_validation_and_default(self) -> None:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        try:
            sb_def = sim_bridge_mod.SimBridge(plant=plant, bridge=br, lib_path=_LIB_PATH)
            try:
                self.assertEqual(sb_def.esc.stale_safe_ns, 300_000_000)
                m_def = sb_def.metrics()
                self.assertEqual(m_def["esc_stale_ms"], 300.0)
                self.assertEqual(m_def["stale_safe_entries"], 0)
                self.assertEqual(m_def["handbacks"], 0)
            finally:
                sb_def.close()

            sb_off = sim_bridge_mod.SimBridge(
                plant=plant, bridge=br, esc_stale_ms=0.0, lib_path=_LIB_PATH
            )
            try:
                self.assertIsNone(sb_off.esc.stale_safe_ns)
                self.assertIsNone(sb_off.metrics()["esc_stale_ms"])
            finally:
                sb_off.close()

            for bad in (-1.0, -0.1, 500.0, 500.1, 1000.0, float("nan"), float("inf")):
                with self.assertRaises(ValueError, msg=f"SimBridge should reject {bad!r}"):
                    sim_bridge_mod.SimBridge(
                        plant=plant, bridge=br, esc_stale_ms=bad, lib_path=_LIB_PATH
                    )

            for bad_cli in ("-1", "-0.1", "500", "500.5", "nan", "inf"):
                with self.assertRaises(ValueError, msg=f"CLI should reject --esc-stale-ms {bad_cli}"):
                    sim_bridge_mod.main(["--esc-stale-ms", bad_cli])
        finally:
            br.release()

    def test_20_cli_500hz_fake_guest_stale_safe_and_handback_in_air(self) -> None:
        """End-to-end 500 Hz fake guest: short stall -> esc_cmd_stale -> handback_in_air -> hover."""
        assert _TMP_DIR is not None
        shm_path = Path(_TMP_DIR.name) / "cli500_hb_shm.bin"
        log_path = Path(_TMP_DIR.name) / "cli500_hb.jsonl"
        json_path = Path(_TMP_DIR.name) / "cli500_hb_metrics.json"
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = sim_bridge_mod.main(
                [
                    "--shm", str(shm_path),
                    "--log", str(log_path),
                    "--seconds", "10",
                    "--pace", "realtime",
                    "--publish-every", "2",
                    "--fake-guest",
                    "--guest-args", "--on-new-frame --stall-at 3.5 --stall-for 0.8",
                    "--json", str(json_path),
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        m = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(m["publish_every"], 2)
        self.assertEqual(m["esc_stale_ms"], 300.0)
        self.assertEqual(m["stale_safe_entries"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(m["safe_entries"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(m["handbacks"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(m["rearms"], 0, json.dumps(m["mode_changes"]))
        self.assertEqual(m["touchdowns"], [])
        self.assertEqual(m["esc_mode"], "GUEST")

        mcs = m["mode_changes"]
        safe_mcs = [c for c in mcs if c["to"] == "SAFE"]
        self.assertEqual(len(safe_mcs), 1, json.dumps(mcs))
        self.assertEqual(safe_mcs[0]["reason"], "esc_cmd_stale")
        self.assertIsNone(safe_mcs[0]["tier"])
        self.assertIsNotNone(safe_mcs[0].get("last_fresh_sim_ns"))
        stale_delta_ns = int(safe_mcs[0]["sim_time_ns"]) - int(safe_mcs[0]["last_fresh_sim_ns"])
        self.assertGreaterEqual(stale_delta_ns, 300_000_000)
        self.assertLessEqual(stale_delta_ns, 300_000_000 + 2_000_000)

        hb_mcs = [c for c in mcs if c["from"] == "SAFE" and c["to"] == "GUEST"]
        self.assertEqual(len(hb_mcs), 1, json.dumps(mcs))
        self.assertEqual(hb_mcs[0]["reason"], "handback_in_air")

        final_err = _dist3(m["final_pos"], (0.0, 0.0, 1.0))
        self.assertLess(final_err, 0.10, f"final_pos={m['final_pos']}")
        print(
            f"  [sb 20 cli_500hz_handback] stale_dt_ms={stale_delta_ns / 1e6:.1f} "
            f"final_err={final_err:.4f}m"
        )

    def test_21_cli_500hz_fake_guest_long_stall_lands_and_rearms(self) -> None:
        """End-to-end 500 Hz fake guest: long stall -> esc_cmd_stale -> LANDED -> re-arm."""
        assert _TMP_DIR is not None
        shm_path = Path(_TMP_DIR.name) / "cli500_land_shm.bin"
        log_path = Path(_TMP_DIR.name) / "cli500_land.jsonl"
        json_path = Path(_TMP_DIR.name) / "cli500_land_metrics.json"
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = sim_bridge_mod.main(
                [
                    "--shm", str(shm_path),
                    "--log", str(log_path),
                    "--seconds", "15",
                    "--pace", "realtime",
                    "--publish-every", "2",
                    "--fake-guest",
                    "--guest-args", "--on-new-frame --stall-at 3.0 --stall-for 5.0",
                    "--json", str(json_path),
                ]
            )
        self.assertEqual(rc, 0, err_buf.getvalue())
        m = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(m["publish_every"], 2)
        self.assertEqual(m["esc_stale_ms"], 300.0)
        self.assertEqual(m["stale_safe_entries"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(m["safe_entries"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(m["handbacks"], 0, json.dumps(m["mode_changes"]))
        self.assertEqual(m["rearms"], 1, json.dumps(m["mode_changes"]))
        self.assertEqual(len(m["touchdowns"]), 1)
        self.assertFalse(m["touchdowns"][0]["crashed"])
        self.assertEqual(m["esc_mode"], "GUEST")

        mcs = m["mode_changes"]
        safe_mcs = [c for c in mcs if c["to"] == "SAFE"]
        landed_mcs = [c for c in mcs if c["to"] == "LANDED"]
        rearm_mcs = [c for c in mcs if c["from"] == "LANDED" and c["to"] == "GUEST"]
        self.assertEqual(len(safe_mcs), 1, json.dumps(mcs))
        self.assertEqual(safe_mcs[0]["reason"], "esc_cmd_stale")
        stale_delta_ns = int(safe_mcs[0]["sim_time_ns"]) - int(safe_mcs[0]["last_fresh_sim_ns"])
        self.assertGreaterEqual(stale_delta_ns, 300_000_000)
        self.assertLessEqual(stale_delta_ns, 300_000_000 + 2_000_000)
        self.assertEqual(len(landed_mcs), 1, json.dumps(mcs))
        self.assertEqual(len(rearm_mcs), 1, json.dumps(mcs))
        self.assertEqual(rearm_mcs[0]["reason"], "rearmed_fresh_cmds")

        final_err = _dist3(m["final_pos"], (0.0, 0.0, 1.0))
        self.assertLess(final_err, 0.10, f"final_pos={m['final_pos']}")
        print(
            f"  [sb 21 cli_500hz_land_rearm] stale_dt_ms={stale_delta_ns / 1e6:.1f} "
            f"td_vz={m['touchdowns'][0]['vz_mps']:.3f}m/s final_err={final_err:.4f}m"
        )

    def test_22_inproc_handback_then_second_safe_reengages_safe_descent(self) -> None:
        """Disengage on in-air hand-back, then re-engage SafeDescent cleanly on a second SAFE."""
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        sb = sim_bridge_mod.SimBridge(
            plant=plant,
            bridge=br,
            publish_every=2,
            esc_cmd_period_ns=2_000_000,
            esc_arm_gap_ns=6_000_000,
            esc_stale_ms=300.0,
            lib_path=_LIB_PATH,
        )
        guest_ctl = hover_c.HoverController(_LIB_PATH, plant.params())
        ref = (0.0, 0.0, 1.0)
        default_dt = plant.dt
        last_host_seq: int | None = None
        prev_sim_ns: int | None = None
        was_stalled = False

        if br.header()["host_seq"] == 0:
            br.write_state(plant.state())

        disengaged_after_handback = False
        second_engage_z: float | None = None
        try:
            for step_idx in range(17_000):
                stalled = (3_500 <= step_idx < 4_300) or (7_000 <= step_idx < 12_000)
                if stalled:
                    was_stalled = True
                else:
                    if was_stalled:
                        guest_ctl.reset()
                        prev_sim_ns = None
                        was_stalled = False
                    got = br.read_state()
                    if got is not None and got[1] > 0:
                        st, sseq = got
                        if sseq != last_host_seq:
                            if prev_sim_ns is not None:
                                dt_s = (st.sim_time_ns - prev_sim_ns) / 1e9
                                step_dt = dt_s if 0.0 < dt_s <= 0.05 else default_dt
                            else:
                                step_dt = default_dt
                            last_host_seq = sseq
                            prev_sim_ns = st.sim_time_ns
                            u = guest_ctl.step(st, ref, 0.0, step_dt)
                            br.write_cmd(
                                abi.Cmd(
                                    guest_mono_ns=(step_idx + 1) * 1_000_000,
                                    motor=u,
                                    heartbeat=int(sseq // 2),
                                )
                            )

                sb.step()
                if sb.esc.handbacks == 1 and sb.esc.safe_entries == 1 and not sb.safe.engaged:
                    disengaged_after_handback = True
                if second_engage_z is None and sb.esc.safe_entries == 2 and sb.safe.engaged:
                    second_engage_z = sb.safe.engage_z

            m = sb.metrics()
        finally:
            sb.close()
            br.release()

        self.assertTrue(disengaged_after_handback)
        self.assertIsNotNone(second_engage_z)
        assert second_engage_z is not None
        self.assertGreater(second_engage_z, 0.5)
        self.assertEqual(m["safe_entries"], 2)
        self.assertEqual(m["stale_safe_entries"], 2)
        self.assertEqual(m["handbacks"], 1)
        self.assertEqual(m["rearms"], 1)
        self.assertEqual(len(m["touchdowns"]), 1)
        self.assertFalse(m["touchdowns"][0]["crashed"])
        self.assertLess(m["touchdowns"][0]["vz_mps"], 0.5)
        self.assertEqual(m["esc_mode"], "GUEST")
        final_err = _dist3(m["final_pos"], ref)
        self.assertLess(final_err, 0.05)
        print(
            f"  [sb 22 second_safe] second_engage_z={second_engage_z:.3f}m "
            f"td_vz={m['touchdowns'][0]['vz_mps']:.3f}m/s final_err={final_err:.4f}m"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
