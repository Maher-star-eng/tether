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
        qmp: qmp_watch.QmpClient | None = None,
    ) -> tuple[Any, abi.Bridge, Any, hover_c.HoverController]:
        assert _LIB_PATH is not None
        buf = bytearray(abi.SHM_MIN)
        br = abi.Bridge(buf)
        plant = plant_mod.QuadPlant()
        sb = sim_bridge_mod.SimBridge(
            plant=plant,
            bridge=br,
            qmp=qmp,
            fake_wdt_ms=fake_wdt_ms,
            lib_path=_LIB_PATH,
        )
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
        plant, br, sb, guest_ctl = self._new_bridge_env(fake_wdt_ms=300.0)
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
        plant, br, sb, guest_ctl = self._new_bridge_env(fake_wdt_ms=0.0)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
