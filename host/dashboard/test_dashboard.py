# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Unit and integration tests for host/dashboard/dashboard.py (stdlib only; no MuJoCo required).

Run: python3 -m unittest discover -s host/dashboard -p "test_*.py" -v
"""
from __future__ import annotations

import ctypes
import http.client
import io
import json
import mmap
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
import urllib.request
import contextlib

_HERE = Path(__file__).resolve().parent
_BRIDGE_DIR = _HERE.parents[0] / "bridge"
for _p in (str(_HERE), str(_BRIDGE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import abi  # noqa: E402
import dashboard  # noqa: E402


def _create_writable_shm(path: Path) -> tuple[Any, mmap.mmap, abi.Bridge]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w+b") as init_f:
        init_f.truncate(abi.SHM_MIN)
    f = open(path, "r+b")
    mm = mmap.mmap(f.fileno(), abi.SHM_MIN)
    br = abi.Bridge(mm)
    br.init_header()
    return f, mm, br


class TestDashboard(unittest.TestCase):
    def test_1_readonly_seqlock_reader_exact_and_odd_seq_rejected(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            shm_path = Path(tmp) / "shm.bin"
            f_rw, mm_rw, br = _create_writable_shm(shm_path)
            reader = dashboard.ReadOnlyShmReader(shm_path)
            try:
                self.assertTrue(reader.open_if_valid())

                states = [
                    abi.State(
                        sim_time_ns=1_000_000,
                        pos=(0.25, -0.5, 1.0),
                        vel=(0.0, 0.125, -0.25),
                        quat=(1.0, 0.0, 0.0, 0.0),
                        omega=(0.01, -0.02, 0.03),
                    ),
                    abi.State(
                        sim_time_ns=2_000_000,
                        pos=(-1.5, 2.25, 0.875),
                        vel=(0.5, -0.5, 0.125),
                        quat=(0.9238795, 0.3826834, 0.0, 0.0),
                        omega=(0.0, 0.25, -0.125),
                    ),
                ]
                for idx, st_in in enumerate(states, start=1):
                    br.write_state(st_in)
                    expected_st = abi.State.unpack(st_in.pack())
                    got = reader.read_state()
                    self.assertIsNotNone(got)
                    assert got is not None
                    st_out, seq_out = got
                    self.assertEqual(seq_out, idx * 2)
                    self.assertEqual(st_out, expected_st)

                cmd_in = abi.Cmd(
                    guest_mono_ns=987_654_321,
                    motor=(0.4, 0.45, 0.5, 0.35),
                    heartbeat=2,
                )
                br.write_cmd(cmd_in)
                got_cmd = reader.read_cmd()
                self.assertIsNotNone(got_cmd)
                assert got_cmd is not None
                self.assertEqual(got_cmd[0], abi.Cmd.unpack(cmd_in.pack()))
                self.assertEqual(got_cmd[1], 2)

                # Hold host_seq odd: read_state must never return an in-flight block.
                br._host_seq.value = 5
                self.assertIsNone(reader.read_state())
                self.assertIsNone(dashboard.read_state_ro(reader.mm))  # type: ignore[arg-type]

                # Hold guest_seq odd: read_cmd must never return an in-flight block.
                br._guest_seq.value = 3
                self.assertIsNone(reader.read_cmd())

                # Complete write back to even seq -> readable again.
                br._host_seq.value = 6
                got_after = reader.read_state()
                self.assertIsNotNone(got_after)
                assert got_after is not None
                self.assertEqual(got_after[1], 6)
            finally:
                reader.close()
                br.release()
                mm_rw.close()
                f_rw.close()

    def test_2_dashboard_mmap_is_strictly_read_only(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            shm_path = Path(tmp) / "shm_ro.bin"
            log_path = Path(tmp) / "events.jsonl"
            f_rw, mm_rw, br = _create_writable_shm(shm_path)
            hub = dashboard.DashboardHub(shm_path=shm_path, log_path=log_path)
            try:
                self.assertTrue(hub.reader.open_if_valid())
                ro_mm = hub.reader.mm
                self.assertIsNotNone(ro_mm)
                assert ro_mm is not None

                with self.assertRaises(TypeError):
                    ro_mm[0] = 0xFF
                with self.assertRaises(TypeError):
                    ro_mm[0:4] = b"FAIL"
                with self.assertRaises(TypeError):
                    ctypes.c_uint64.from_buffer(ro_mm, 0)
            finally:
                hub.stop()
                br.release()
                mm_rw.close()
                f_rw.close()

    def test_3_jsonl_tailer_append_partial_truncate_malformed_and_missing(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            log_path = Path(tmp) / "bridge.jsonl"
            tailer = dashboard.JsonlTailer(log_path)

            # 1. Missing file is waited for without error.
            self.assertEqual(tailer.poll(), [])
            self.assertEqual(tailer.status, "waiting")

            # 2. Appended complete lines are delivered once each.
            with open(log_path, "wb") as f:
                f.write(b'{"event":"A","n":1}\n{"event":"B","n":2}\n')
            self.assertEqual(tailer.poll(), [{"event": "A", "n": 1}, {"event": "B", "n": 2}])
            self.assertEqual(tailer.status, "ok")
            self.assertEqual(tailer.poll(), [])

            # 3. Partial line is held until its newline arrives.
            with open(log_path, "ab") as f:
                f.write(b'{"event":"PARTIAL","ok":')
            self.assertEqual(tailer.poll(), [])
            self.assertEqual(tailer.malformed_lines, 0)

            with open(log_path, "ab") as f:
                f.write(b"true}\n")
            self.assertEqual(tailer.poll(), [{"event": "PARTIAL", "ok": True}])
            self.assertEqual(tailer.malformed_lines, 0)

            # 4. Malformed lines (bad JSON and non-dict JSON) are counted and skipped.
            with open(log_path, "ab") as f:
                f.write(b"not-json-at-all\n[1,2,3]\n{\"event\":\"GOOD\"}\n{bad\n")
            self.assertEqual(tailer.poll(), [{"event": "GOOD"}])
            self.assertEqual(tailer.malformed_lines, 3)

            # 5. Truncated file (size < offset) restarts from 0.
            with open(log_path, "wb") as f:
                f.write(b'{"event":"AFTER_TRUNC"}\n')
            self.assertEqual(tailer.poll(), [{"event": "AFTER_TRUNC"}])

            # 6. Replaced file (os.replace, even when larger than offset) restarts from 0.
            replacement = Path(tmp) / "replacement.jsonl"
            replacement.write_bytes(
                b'{"event":"REPL_1","pad":"' + (b"x" * 120) + b'"}\n{"event":"REPL_2"}\n'
            )
            os.replace(replacement, log_path)
            got_repl = tailer.poll()
            self.assertEqual([r["event"] for r in got_repl], ["REPL_1", "REPL_2"])

    def test_4_derived_state_scripted_fault_episode_and_banner(self) -> None:
        tracker = dashboard.EventStateTracker()
        scripted = [
            {
                "src": "esc",
                "event": "MODE",
                "from": "DISARMED",
                "to": "GUEST",
                "reason": "armed_50_fresh",
                "sim_time_ns": 50_000_000,
                "tier": None,
                "fault_id": None,
            },
            {
                "src": "sim-bridge",
                "event": "STATS",
                "sim_time_ns": 5_000_000_000,
                "mode": "GUEST",
                "safe_phase": "IDLE",
                "label": "MuJoCo sim on host (fake-wdt host emulation; no QEMU)",
                "last_fresh_sim_ns": 5_000_000_000,
                "max_stale_ms": 0.0,
            },
            {
                "src": "fake-wdt",
                "event": "WATCHDOG",
                "sim_time_ns": 5_300_000_000,
                "tier": 3,
                "fault_id": "f-wdt-1",
                "timeout_ms": 300.0,
                "label": "host emulation of i6300esb (no QEMU)",
            },
            {
                "src": "esc",
                "event": "MODE",
                "from": "GUEST",
                "to": "SAFE",
                "reason": "fake-wdt",
                "sim_time_ns": 5_300_000_000,
                "tier": 3,
                "fault_id": "f-wdt-1",
                "last_fresh_sim_ns": 5_000_000_000,
            },
            {
                "src": "safe-descent",
                "event": "TOUCHDOWN",
                "sim_time_ns": 8_280_000_000,
                "sim_time_s": 8.28,
                "vz_mps": 0.14,
                "tilt_deg": 0.25,
                "crashed": False,
            },
            {
                "src": "esc",
                "event": "MODE",
                "from": "SAFE",
                "to": "LANDED",
                "reason": "touchdown_confirmed",
                "sim_time_ns": 8_480_000_000,
                "tier": None,
                "fault_id": None,
            },
            {
                "src": "esc",
                "event": "MODE",
                "from": "LANDED",
                "to": "GUEST",
                "reason": "rearmed_200_fresh",
                "sim_time_ns": 12_200_000_000,
                "tier": None,
                "fault_id": None,
            },
        ]

        for ev in scripted:
            tracker.apply(ev)

        d = tracker.snapshot_derived()
        self.assertEqual(d["mode"], "GUEST")
        self.assertAlmostEqual(d["mode_since_sim_s"], 12.2, places=6)
        self.assertEqual(d["label"], "MuJoCo sim on host (fake-wdt host emulation; no QEMU)")

        rst = d["last_reset"]
        self.assertIsNotNone(rst)
        assert rst is not None
        self.assertEqual(rst["kind"], "WATCHDOG")
        self.assertEqual(rst["src"], "fake-wdt")
        self.assertTrue(rst["host_emulation"])
        self.assertAlmostEqual(rst["sim_time_s"], 5.3, places=6)

        flt = d["last_fault"]
        self.assertIsNotNone(flt)
        assert flt is not None
        self.assertEqual(flt["trigger_src"], "fake-wdt")
        self.assertEqual(flt["tier"], 3)
        self.assertEqual(flt["fault_id"], "f-wdt-1")
        self.assertAlmostEqual(flt["trigger_sim_time_s"], 5.3, places=6)
        self.assertAlmostEqual(flt["detection_latency_ms"], 300.0, places=3)
        self.assertAlmostEqual(flt["time_to_touchdown_s"], 2.98, places=6)
        self.assertAlmostEqual(flt["time_to_landed_s"], 3.18, places=6)
        self.assertAlmostEqual(flt["time_to_rearm_s"], 6.9, places=6)
        self.assertAlmostEqual(flt["touchdown_vz_mps"], 0.14, places=6)
        self.assertAlmostEqual(flt["touchdown_tilt_deg"], 0.25, places=6)
        self.assertFalse(flt["crashed"])

        # Future guest BOOT_CAUSE updates banner with raw payload and host_emulation=False.
        tracker.apply(
            {
                "src": "flightctl",
                "event": "BOOT_CAUSE",
                "sim_time_ns": 12_300_000_000,
                "cause": "i6300esb_reset",
                "boot_seq": 2,
            }
        )
        rst2 = tracker.snapshot_derived()["last_reset"]
        assert rst2 is not None
        self.assertEqual(rst2["kind"], "BOOT_CAUSE")
        self.assertFalse(rst2["host_emulation"])
        self.assertEqual(rst2["data"], {"cause": "i6300esb_reset", "boot_seq": 2})

    def test_5_http_static_whitelist_snapshot_sse_and_bind_guard(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            shm_path = Path(tmp) / "http_shm.bin"
            log_path = Path(tmp) / "http_events.jsonl"
            log_path.write_text("", encoding="utf-8")

            # Default host is 127.0.0.1; 0.0.0.0 without --allow-remote is refused.
            with self.assertRaises(ValueError):
                dashboard.validate_bind_host("0.0.0.0", allow_remote=False)
            dashboard.validate_bind_host("0.0.0.0", allow_remote=True)

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = dashboard.main(["--shm", str(shm_path), "--log", str(log_path), "--host", "0.0.0.0"])
            self.assertNotEqual(rc, 0)

            f_rw, mm_rw, br = _create_writable_shm(shm_path)
            br.write_state(abi.State(sim_time_ns=1_000_000, pos=(0.0, 0.0, 1.0)))

            server = dashboard.create_server(shm_path=shm_path, log_path=log_path, port=0)
            self.assertEqual(server.server_address[0], "127.0.0.1")
            port = int(server.server_address[1])
            server.hub.start()
            srv_thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            )
            srv_thread.start()

            writer_stop = threading.Event()
            writer_thread: threading.Thread | None = None
            try:
                # 1. GET / and the three static files return 200 with right Content-Type + no-store.
                expected_routes = [
                    ("/", "text/html"),
                    ("/static/index.html", "text/html"),
                    ("/static/app.js", "application/javascript"),
                    ("/static/style.css", "text/css"),
                ]
                for route, expected_ct in expected_routes:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{route}", timeout=2.0) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))
                        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                        body = resp.read()
                        self.assertGreater(len(body), 50)

                # 2. Traversal and non-whitelisted static paths return 404 (send un-normalized path).
                for bad_path in (
                    "/static/../dashboard.py",
                    "/static/..%2fdashboard.py",
                    "/static/dashboard.py",
                    "/static/other.js",
                    "/nope",
                ):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
                    try:
                        conn.request("GET", bad_path)
                        r_bad = conn.getresponse()
                        r_bad.read()
                        self.assertEqual(r_bad.status, 404, f"expected 404 for {bad_path}")
                    finally:
                        conn.close()

                # 3. GET /api/snapshot returns valid JSON with expected top-level keys.
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/snapshot", timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("application/json", resp.headers.get("Content-Type", ""))
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    snap = json.loads(resp.read().decode("utf-8"))
                for key in ("status", "derived", "last_stats", "events", "trace", "cursors"):
                    self.assertIn(key, snap)

                # 4. GET /stream delivers >= 1 trace message and >= 1 event message within 2 s.
                def _writer() -> None:
                    sim_ns = 2_000_000
                    idx = 0
                    while not writer_stop.is_set():
                        sim_ns += 5_000_000
                        idx += 1
                        br.write_cmd(
                            abi.Cmd(
                                guest_mono_ns=sim_ns,
                                motor=(0.41, 0.41, 0.41, 0.41),
                                heartbeat=idx,
                            )
                        )
                        br.write_state(
                            abi.State(
                                sim_time_ns=sim_ns,
                                pos=(0.0, 0.0, 1.0),
                                vel=(0.0, 0.0, 0.0),
                            )
                        )
                        if idx % 4 == 1:
                            with open(log_path, "a", encoding="utf-8") as lf:
                                lf.write(
                                    json.dumps(
                                        {
                                            "sim_time_ns": sim_ns,
                                            "src": "esc",
                                            "event": "MODE",
                                            "from": "DISARMED",
                                            "to": "GUEST",
                                        }
                                    )
                                    + "\n"
                                )
                                lf.flush()
                        writer_stop.wait(0.01)

                sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.5)
                try:
                    sse_conn.request("GET", "/stream")
                    sse_resp = sse_conn.getresponse()
                    self.assertEqual(sse_resp.status, 200)
                    self.assertIn("text/event-stream", sse_resp.headers.get("Content-Type", ""))

                    writer_thread = threading.Thread(target=_writer, daemon=True)
                    writer_thread.start()

                    got_trace = False
                    got_event = False
                    cur_event_type = ""
                    deadline = time.perf_counter() + 2.0
                    while time.perf_counter() < deadline and not (got_trace and got_event):
                        raw = sse_resp.fp.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event:"):
                            cur_event_type = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            payload = json.loads(line.split(":", 1)[1].strip())
                            if cur_event_type == "trace" and payload.get("samples"):
                                got_trace = True
                            elif cur_event_type == "event" and payload.get("event"):
                                got_event = True

                    self.assertTrue(got_trace, "did not receive SSE trace message within 2 s")
                    self.assertTrue(got_event, "did not receive SSE event message within 2 s")
                finally:
                    sse_conn.close()
            finally:
                writer_stop.set()
                if writer_thread is not None:
                    writer_thread.join(timeout=2.0)
                server.shutdown()
                server.hub.stop()
                server.server_close()
                srv_thread.join(timeout=2.0)
                br.release()
                mm_rw.close()
                f_rw.close()

    def test_6_failed_cmd_and_state_reads_record_null_and_count_failures(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            shm_path = Path(tmp) / "null_cmd_shm.bin"
            log_path = Path(tmp) / "null_cmd.jsonl"
            log_path.write_text("", encoding="utf-8")
            f_rw, mm_rw, br = _create_writable_shm(shm_path)
            hub = dashboard.DashboardHub(shm_path=shm_path, log_path=log_path)
            try:
                # 1. Valid guest command + state frame -> exact values, 0 failures.
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=1_000_000,
                        motor=(0.42, 0.43, 0.44, 0.45),
                        heartbeat=1,
                    )
                )
                br.write_state(abi.State(sim_time_ns=1_000_000, pos=(0.0, 0.0, 1.0)))
                self.assertEqual(hub._sample_once(), "sampled")
                snap1 = hub.snapshot_dict()
                self.assertEqual(len(snap1["trace"]), 1)
                self.assertEqual(snap1["trace"][0][6:10], [0.42, 0.43, 0.44, 0.45])
                self.assertEqual(snap1["trace"][0][10], 0)
                self.assertEqual(snap1["status"]["cmd_read_failures"], 0)
                self.assertEqual(snap1["status"]["state_read_failures"], 0)

                # 2. Writer holds guest_seq odd while sampler runs on a live background thread.
                hub.start()
                br._guest_seq.value = 3  # odd -> in-flight guest write
                br.write_state(abi.State(sim_time_ns=2_000_000, pos=(0.0, 0.0, 1.0)))

                deadline = time.perf_counter() + 2.0
                while time.perf_counter() < deadline:
                    snap2 = hub.snapshot_dict()
                    if len(snap2["trace"]) >= 2:
                        break
                    time.sleep(0.01)

                snap2 = hub.snapshot_dict()
                st2 = hub.status_dict()
                self.assertGreaterEqual(len(snap2["trace"]), 2)
                odd_sample = snap2["trace"][1]
                # Must be null (None), NEVER 0 or 0.0!
                self.assertEqual(odd_sample[6:10], [None, None, None, None])
                self.assertIsNone(odd_sample[10])
                self.assertGreaterEqual(snap2["status"]["cmd_read_failures"], 1)
                self.assertGreaterEqual(st2["cmd_read_failures"], 1)

                # 3. Holding host_seq odd increments state_read_failures without adding a torn sample.
                trace_len_before = len(snap2["trace"])
                br._host_seq.value = 5  # odd -> in-flight host state write
                deadline_st = time.perf_counter() + 2.0
                while time.perf_counter() < deadline_st:
                    if hub.status_dict()["state_read_failures"] >= 1:
                        break
                    time.sleep(0.01)
                self.assertGreaterEqual(hub.snapshot_dict()["status"]["state_read_failures"], 1)
                self.assertEqual(len(hub.snapshot_dict()["trace"]), trace_len_before)

                # 4. Restoring even sequences and writing a fresh command restores motor values.
                br._host_seq.value = 4
                br._guest_seq.value = 4
                br.write_cmd(
                    abi.Cmd(
                        guest_mono_ns=3_000_000,
                        motor=(0.61, 0.62, 0.63, 0.64),
                        heartbeat=3,
                    )
                )
                br.write_state(abi.State(sim_time_ns=3_000_000, pos=(0.0, 0.0, 1.0)))

                deadline_rec = time.perf_counter() + 2.0
                while time.perf_counter() < deadline_rec:
                    snap3 = hub.snapshot_dict()
                    if len(snap3["trace"]) >= 3:
                        break
                    time.sleep(0.01)

                snap3 = hub.snapshot_dict()
                self.assertGreaterEqual(len(snap3["trace"]), 3)
                recovered = snap3["trace"][-1]
                self.assertEqual(recovered[6:10], [0.61, 0.62, 0.63, 0.64])
                self.assertIsInstance(recovered[10], int)
            finally:
                hub.stop()
                br.release()
                mm_rw.close()
                f_rw.close()

    def test_features_keep_only_the_advisory_warning(self) -> None:
        tracker = dashboard.EventStateTracker()
        base = {"src": "flightctl", "event": "FEATURES", "via": "evring", "cpu_permille": 5}
        tracker.apply(dict(base))  # plain flightctl -F: no warning fields, nothing to show
        self.assertIsNone(tracker.snapshot_derived()["ai"])
        for warn in (0, 1, 1, 0, 1):
            tracker.apply({**base, "warn": warn, "warn_p_permille": 900 * warn})
        derived = tracker.snapshot_derived()
        self.assertEqual(derived["ai"], {"warn": True, "p_permille": 900, "warnings": 2})
        self.assertEqual(derived["guest_events"], [])
        self.assertEqual(derived["mode"], "DISARMED")

    def test_7_guest_events_via_evring_capped_at_20_newest_last(self) -> None:
        # 1. EventStateTracker keeps only via=="evring", capped at 20, newest last.
        tracker = dashboard.EventStateTracker()
        tracker.apply(
            {
                "sim_time_ns": 1_000_000,
                "src": "esc",
                "event": "MODE",
                "from": "DISARMED",
                "to": "GUEST",
            }
        )
        self.assertEqual(tracker.snapshot_derived()["guest_events"], [])

        for idx in range(25):
            tracker.apply(
                {
                    "t_mono_ns": 1_000_000 + idx,
                    "t_guest_ns": 2_000_000 + idx,
                    "sim_time_ns": (idx + 1) * 10_000_000,
                    "src": "flightctl",
                    "event": f"EV_{idx}",
                    "fault_id": f"f-{idx}" if idx % 2 == 0 else None,
                    "tier": 2 if idx % 3 == 0 else None,
                    "via": "evring",
                    "seq": idx,
                }
            )

        ge = tracker.snapshot_derived()["guest_events"]
        self.assertEqual(len(ge), 20)
        self.assertEqual(ge[0]["event"], "EV_5")
        self.assertEqual(ge[-1]["event"], "EV_24")
        self.assertEqual(ge[-1]["src"], "flightctl")
        self.assertEqual(ge[-1]["fault_id"], "f-24")
        self.assertEqual(ge[-1]["tier"], 2)
        self.assertEqual(ge[-1]["seq"], 24)

        # 2. DashboardHub exposes guest_events in both snapshot_dict and status_dict.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            shm_path = Path(tmp) / "ge_shm.bin"
            log_path = Path(tmp) / "ge_events.jsonl"
            lines = [
                json.dumps(
                    {
                        "sim_time_ns": 1_000_000,
                        "src": "sim-bridge",
                        "event": "HOST_ONLY",
                        "fault_id": None,
                        "tier": None,
                    }
                )
            ]
            for idx in range(22):
                lines.append(
                    json.dumps(
                        {
                            "sim_time_ns": (idx + 1) * 5_000_000,
                            "src": "flightctl",
                            "event": f"HUB_{idx}",
                            "fault_id": f"fid-{idx}" if idx == 21 else None,
                            "tier": None,
                            "via": "evring",
                        }
                    )
                )
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            hub = dashboard.DashboardHub(shm_path=shm_path, log_path=log_path)
            hub.start()
            try:
                deadline = time.perf_counter() + 2.0
                while time.perf_counter() < deadline:
                    snap = hub.snapshot_dict()
                    if len(snap["guest_events"]) == 20 and snap["guest_events"][-1]["event"] == "HUB_21":
                        break
                    time.sleep(0.01)

                snap = hub.snapshot_dict()
                st = hub.status_dict()
                self.assertEqual(len(snap["guest_events"]), 20)
                self.assertEqual(snap["guest_events"][0]["event"], "HUB_2")
                self.assertEqual(snap["guest_events"][-1]["event"], "HUB_21")
                self.assertEqual(snap["guest_events"][-1]["fault_id"], "fid-21")
                self.assertEqual(st["guest_events"], snap["guest_events"])
            finally:
                hub.stop()

    def test_9_blackbox_autopsy_derived_state(self) -> None:
        tracker = dashboard.EventStateTracker()
        self.assertIsNone(tracker.snapshot_derived()["blackbox"])
        tracker.apply(
            {
                "sim_time_ns": 42_000_000_000,
                "src": "sim-bridge",
                "event": "HOST_BLACKBOX_AUTOPSY",
                "bank": 0,
                "verdict": "VCPU_STARVATION",
                "culprit": "seu-inject",
                "culprit_pid": 412,
                "culprit_prio": 255,
                "hog_pm": [998, 997],
                "victim": "kicker",
                "starved_ms": 996.4,
                "buffers": 64,
                "events": 58412,
                "extract_ms_host": 0.92,
                "kev_file": "watchdog-bite.kev",
            }
        )
        bb = tracker.snapshot_derived()["blackbox"]
        self.assertIsNotNone(bb)
        assert bb is not None
        self.assertEqual(bb["source"], "host-qmp")
        self.assertEqual(bb["verdict"], "VCPU_STARVATION")
        self.assertEqual(bb["culprit"], "seu-inject")
        self.assertEqual(bb["culprit_prio"], 255)
        self.assertEqual(bb["events"], 58412)
        self.assertAlmostEqual(bb["extract_ms_host"], 0.92, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
