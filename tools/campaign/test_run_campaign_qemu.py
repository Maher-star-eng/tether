"""Offline CAMP-01 tests, including replay of recorded QNX event order."""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
import json
import io
import mmap
import sys
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import run_campaign_qemu as c

S, MS = c.SEC, c.MS
T = 20 * S
VERSIONS = dict.fromkeys(c.VERSION_KEYS, "test")


def event(src, name, ns, **fields):
    return {"src": src, "event": name, "t_mono_ns": T + ns, "t_guest_ns": 900 * S + ns,
            "t_guest_host_ns": T + ns - MS, **fields}


def process(kind):
    tier = c.TIERS[kind]
    events = [event("flightctl", "FAULT_RX", MS, fault_id=1, fault=c.FAULT_CODES[kind])]
    if kind != "crash":
        events += [event("esc", "MODE", 9 * MS, to="SAFE", reason="esc_cmd_stale"),
                   event("kicker", "CTL_KILL_REQ", 10 * MS, ok=True, pid=4)]
    return events + [event("kicker", {"hang": "HANG", "crash": "CTL_DIED", "overrun": "OVERRUN"}[kind],
                           11 * MS, pid=4, tier=tier),
                     event("flightctl", "START", 12 * MS, pid=5), event("kicker", "RECOVERED", 120 * MS, pid=5)]


def stall():
    return [event("seu-inject", "STALL_BEGIN", MS, fault_id=1),
            event("esc", "MODE", 300 * MS, to="SAFE", reason="esc_cmd_stale"),
            event("qmp", "WATCHDOG", S), event("esc", "SAFE_UPGRADED", S + MS, reason="qmp_watchdog"),
            event("qmp", "RESET", 2 * S), event("esc", "MODE", 5 * S, to="LANDED", reason="safe_descent_landed"),
            event("kicker", "BOOT_CAUSE", 30 * S, cause="WATCHDOG", raw=0x1200),
            event("esc", "MODE", 31 * S, to="GUEST", reason="rearmed_fresh_cmds", **{"from": "LANDED"})]


def pose(ns, mode="GUEST", dist=0.1, tilt=0.0):
    return {"t_mono_ns": T + ns, "mode": mode, "dist_m": dist, "tilt_deg": tilt}


def classify(kind, rows, poses=()):
    return c.classify(kind, 1, T, 4, rows, list(poses))


class Schedule(unittest.TestCase):
    def test_balanced_reproducible_shuffle(self):
        kinds = c.schedule(1000, 42)
        self.assertEqual(Counter(kinds), dict.fromkeys(c.OLD_KINDS, 250))
        self.assertEqual(kinds, c.schedule(1000, 42))
        self.assertNotEqual(kinds, c.schedule(1000, 43))
        for n in (0, -4, 1, 6, 999):
            with self.assertRaises(ValueError):
                c.schedule(n, 42)

    def test_commands(self):
        self.assertEqual(c.fault_command("overrun", 8), "./seu-inject once -f overrun -a 3000 -b 1500 -i 8")
        self.assertIn("seu-inject stall -d 3000 -i 99", c.fault_command("stall", 99))


class Creep(unittest.TestCase):
    MIX = "creep-stall=3,creep-overrun=4,crash=2"

    def test_mix(self):
        mix = c.parse_mix(self.MIX)
        self.assertEqual(list(mix.items()), [("crash", 2), ("creep-overrun", 4), ("creep-stall", 3)])
        kinds = c.schedule(9, 5, mix)
        self.assertEqual(Counter(kinds), mix)
        self.assertEqual(kinds, c.schedule(9, 5, c.parse_mix(self.MIX)))
        for bad in ("", "crash", "crash=0", "crash=1,crash=1", "boom=1", "crash=-1"):
            with self.assertRaises(ValueError):
                c.parse_mix(bad)
        with self.assertRaises(ValueError):
            c.schedule(8, 5, mix)

    def test_ramp_and_commands(self):
        ramps = [c.ramp_ms("creep-stall", 13, fid) for fid in range(1, 201)]
        self.assertTrue(all(2000 <= r <= 6000 for r in ramps))
        self.assertLess(min(ramps), 2500)
        self.assertGreater(max(ramps), 5500)
        self.assertEqual(ramps, [c.ramp_ms("creep-stall", 13, fid) for fid in range(1, 201)])
        self.assertNotEqual(ramps, [c.ramp_ms("creep-stall", 17, fid) for fid in range(1, 201)])
        self.assertEqual([c.ramp_ms(k, 13, 1) for k in c.OLD_KINDS], [0, 0, 0, 0])
        self.assertEqual(c.fault_command("creep-overrun", 8, 2500),
                         "./seu-inject once -f creep-overrun -a 2500 -b 1500 -i 8")
        self.assertIn("seu-inject creep-stall -r 2500 -d 3000 -i 9 ", c.fault_command("creep-stall", 9, 2500))

    def test_creep_overrun_is_judged_as_an_overrun(self):
        rows = [event("flightctl", "FAULT_RX", MS, fault_id=1, fault=5),
                event("esc", "MODE", 9 * MS, to="SAFE", reason="esc_cmd_stale"),
                event("kicker", "CTL_KILL_REQ", 10 * MS, ok=True, pid=4),
                event("kicker", "OVERRUN", 11 * MS, pid=4, tier=2),
                event("flightctl", "START", 12 * MS, pid=5), event("kicker", "RECOVERED", 120 * MS, pid=5)]
        r = classify("creep-overrun", rows)
        self.assertEqual(r["outcome"], "pass", r["checks"])
        self.assertFalse(r["escalated_to_a_bite"])

    def test_creep_stall_bites_after_its_ramp(self):
        ramp = 4000
        rows = stall()
        for row in rows[2:]:
            row["t_mono_ns"] += ramp * MS
        poses = [pose(36 * S)]
        r = c.classify("creep-stall", 1, T, 4, rows, poses, ramp)
        self.assertEqual(r["outcome"], "pass", r["checks"])
        self.assertFalse(r["escalated_to_a_bite"])
        for ms, wanted in [(4499, "fail"), (4500, "pass"), (5500, "pass"), (5501, "fail")]:
            rows[2]["t_mono_ns"] = T + ms * MS
            rows[3]["t_mono_ns"] = T + ms * MS + MS
            self.assertEqual(c.classify("creep-stall", 1, T, 4, rows, poses, ramp)["outcome"], wanted, ms)


class ProcessFaults(unittest.TestCase):
    def test_signed_reaction_and_one_clock(self):
        for kind in ("hang", "overrun", "crash"):
            r = classify(kind, process(kind))
            self.assertEqual(r["outcome"], "pass", r["checks"])
            self.assertEqual(r["endpoints_ms_host"], {"detection": 11, "reaction": None if kind == "crash" else -2,
                                                      "recovery": 109})
            self.assertEqual(r["reaction_status"], "no SAFE needed" if kind == "crash" else "observed")
        rows = process("hang")
        rows[1]["reason"] = "guest_safe_state_req"
        self.assertEqual(classify("hang", rows)["outcome"], "pass")

    def test_wrong_id_pid_type_order_and_missing_evidence(self):
        for at, fields in [(0, {"fault_id": 2}), (0, {"fault": 1}), (1, {"reason": "qmp_watchdog"}),
                           (2, {"ok": False}), (2, {"pid": 3}), (3, {"tier": 3}), (3, {"pid": 3}),
                           (4, {"pid": 4}), (5, {"pid": 4})]:
            rows = process("hang")
            rows[at].update(fields)
            self.assertEqual(classify("hang", rows)["outcome"], "fail", (at, fields))
        rows = process("hang")
        for i in range(len(rows)):
            self.assertEqual(classify("hang", rows[:i] + rows[i + 1:])["outcome"], "fail")
        rows[-2:] = rows[-2:][::-1]
        self.assertEqual(classify("hang", rows)["outcome"], "fail")

    def test_no_safe_requires_the_crash_staleness_window(self):
        rows = process("crash")
        rows[-1]["t_mono_ns"] = T + 300 * MS
        self.assertEqual(classify("crash", rows)["outcome"], "pass")
        rows[-1]["t_mono_ns"] += 1
        self.assertEqual(classify("crash", rows)["outcome"], "fail")

    def test_absolute_deadline_and_escalations_even_without_fault_rx(self):
        rows = process("overrun")
        rows[-1]["t_mono_ns"] = T + 30 * S
        self.assertEqual(classify("overrun", rows)["outcome"], "pass")
        rows[-1]["t_mono_ns"] += 1
        self.assertIsNone(classify("overrun", rows)["endpoints_ms_host"]["recovery"])
        for kind in ("crash", "hang", "overrun"):
            result = classify(kind, [event("qmp", "WATCHDOG", 31 * S)])
            self.assertTrue(result["escalated_to_a_bite"])
            self.assertEqual(result["outcome"], "fail")
            self.assertFalse(classify(kind, [event("qmp", "WATCHDOG", -1)])["escalated_to_a_bite"])

    def test_replay_recorded_sequences(self):
        demo = json.loads((c.REPO / "results/demo-qemu-1.json").read_bytes())
        kh = json.loads((c.REPO / "results/kh-qemu-g286.json").read_bytes())
        for suite, step, key, kind in [(demo, "2", "host_log_records", "crash"), (demo, "3", "host_log_records", "hang"),
                                       (kh, "5", "fault_1_host_log_records", "overrun")]:
            f = next(x for x in suite["faults"] if x["kind"] == kind)
            start = f["attempts"][0]["t_command_sent_host_ns"]
            r = c.classify(kind, f["fault_id"], start, f["old_pid"], suite["steps"][step]["outputs"][key], [])
            self.assertEqual(r["outcome"], "pass", (kind, r["checks"]))


class Stall(unittest.TestCase):
    def test_rearm_and_position_within_120_seconds(self):
        rows = stall()
        poses = [pose(30 * S), pose(32 * S, "LANDED"), pose(33 * S, dist=0.1001), pose(120 * S)]
        result = classify("stall", rows, poses)
        self.assertEqual(result["outcome"], "pass", result["checks"])
        self.assertEqual(result["endpoints_ms_host"], {"detection": 1000, "reaction": 1, "recovery": 119000})
        poses[-1]["t_mono_ns"] += 1
        self.assertEqual(classify("stall", rows, poses)["outcome"], "fail")

    def test_required_sequence_and_bounds_before_rounding(self):
        rows = stall()
        self.assertEqual(classify("stall", rows[1:], [pose(32 * S)])["outcome"], "pass")
        for index in (2, 3, 4, 5, 6, 7):
            self.assertEqual(classify("stall", rows[:index] + rows[index + 1:], [pose(32 * S)])["outcome"], "fail")
        for ns, wanted in [(800 * MS - 1, "fail"), (800 * MS, "pass"), (1500 * MS, "pass"), (1500 * MS + 1, "fail")]:
            rows[2]["t_mono_ns"] = T + ns
            rows[3]["t_mono_ns"] = T + ns + 300 * MS
            self.assertEqual(classify("stall", rows, [pose(32 * S)])["outcome"], wanted)
        rows = stall()
        rows[3]["t_mono_ns"] = rows[2]["t_mono_ns"] + 300 * MS + 1
        self.assertEqual(classify("stall", rows, [pose(32 * S)])["outcome"], "fail")
        rows = stall()
        rows[-2]["cause"] = "NORMAL"
        self.assertEqual(classify("stall", rows, [pose(32 * S)])["outcome"], "fail")
        rows = stall()
        rows.insert(-1, event("qmp", "WATCHDOG", 30 * S))
        self.assertEqual(classify("stall", rows, [pose(32 * S)])["outcome"], "fail")


class Statistics(unittest.TestCase):
    def test_upper_bounds(self):
        self.assertEqual(c.failure_bound(250, 0)["upper_95"], 0.012)
        self.assertIsNone(c.failure_bound(0, 0)["upper_95"])
        self.assertEqual(c.failure_bound(4, 4)["upper_95"], 1)
        self.assertAlmostEqual(c.failure_bound(2, 1)["upper_95"], 0.95 ** 0.5)
        self.assertAlmostEqual(c.failure_bound(250, 249)["upper_95"], 0.95 ** (1 / 250))
        for n, k in [(0, 1), (10, -1)]:
            with self.assertRaises(ValueError):
                c.failure_bound(n, k)

    def test_group_denominators_missing_endpoints_and_failed_samples(self):
        rows = []
        for i, kind in enumerate(("crash", "overrun", "hang", "stall")):
            events = stall() if kind == "stall" else process(kind)
            if kind == "hang":
                events.append(event("qmp", "WATCHDOG", S))
            rows.append({**classify(kind, events, [pose(32 * S)]), "fault_id": i + 1, "class": kind,
                         "tier": c.TIERS[kind], "vm_stalls_over_100_ms": [],
                         "command_gaps_of_5_or_more_host_steps": [], "session": "test", "versions": VERSIONS})
        r = c.summarize(rows, 8, 42, VERSIONS, "stopped")
        self.assertFalse(r["complete"])
        self.assertEqual(r["outcomes"], {"pass": 3, "fail": 1})
        self.assertEqual(r["per_tier"]["2"]["endpoints_ms_host"]["reaction"],
                         {"n": 2, "p50": -2, "p99": -2, "max": -2})
        self.assertEqual(r["per_class"]["crash"]["endpoints_ms_host"]["reaction"]["n"], 0)
        self.assertEqual(r["tier_1_2_escalations_to_a_bite"]["fault_ids"], [3])
        self.assertEqual(r["per_class"]["hang"]["failure_rate"]["failures"], 1)


class SpacingAndDiagnostics(unittest.TestCase):
    def test_five_seconds_of_fresh_guest_hover(self):
        h = c.Hover()
        for i in range(251):
            h.update(pose(i * 20 * MS))
        self.assertTrue(h.ready(T + 5 * S, T))
        self.assertFalse(h.ready(T + 5 * S, T + 1))
        self.assertFalse(h.ready(T + 6 * S, T))
        for p in (pose(6 * S, "SAFE"), pose(6 * S, dist=0.101), pose(6 * S, tilt=5)):
            h.update(p)
            self.assertIsNone(h.since)

    def test_trace_blocks_cross_boundaries_and_clock_reset(self):
        flags = c.TraceFlags()
        def feed(times, fresh, guest):
            return flags.feed(dict(t_host_start_ns=times, fresh=fresh, guest_mono_ns=guest))
        self.assertFalse(feed([T, T + MS], [1, 0], [999, -1]))
        self.assertFalse(feed([T + 2 * MS, T + 3 * MS], [0, 0], [-1, -1]))
        out = feed([T + 103 * MS + 1, T + 104 * MS], [0, 1], [-1, 1])
        self.assertEqual([e["event"] for e in out], ["STEP_STALL", "COMMAND_GAP"])
        self.assertEqual(out[1]["gap_steps"], 5)
        self.assertEqual(c.diagnostics(out, T + S, T + 2 * S)["command_gaps_of_5_or_more_host_steps"][0]["label"],
                         "guest_pause")
        self.assertEqual(c.diagnostics(out, T + MS, T + 2 * S)["command_gaps_of_5_or_more_host_steps"][0]["label"],
                         "fault_gap")
        d = c.diagnostics(out + [event("qmp", "WATCHDOG", 20 * MS)], T, T + 2 * S)
        self.assertEqual(len(d["vm_stalls_over_100_ms"]), 1)
        self.assertEqual(d["command_gaps_of_5_or_more_host_steps"][0]["label"], "bite_reboot")
        self.assertIsNone(d["command_gaps_of_5_or_more_host_steps"][0]["guest_gap_ms_guest_clock"])


class Journal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.kinds = c.schedule(4, 1)
        self.j = c.Journal(self.directory, 1, self.kinds, False)

    def resume(self):
        return c.Journal(self.directory, 1, self.kinds, True)

    def test_failures_are_durable_and_resume_advances_once(self):
        intent = self.j.begin("first", VERSIONS)
        self.j.finish({**intent, **c.interrupted()})
        c.atomic_json(self.j.pending, intent)  # process died after fsync, before unlink
        j = self.resume()
        self.assertEqual(j.rows, self.j.rows)
        self.assertFalse(j.pending.exists())
        self.assertEqual(j.begin("second", VERSIONS)["fault_id"], 2)
        self.assertEqual(len(self.resume().rows), 2)  # died after intent, before outcome
        self.assertEqual(len(self.resume().rows), 2)
        self.assertEqual(len(j.path.read_bytes().splitlines()), 2)

    def test_torn_append_requires_matching_intent(self):
        self.j.begin("first", VERSIONS)
        self.j.path.write_bytes(b'{"outco')
        self.assertEqual(self.resume().rows[0]["outcome"], "fail")
        with self.j.path.open("ab") as f:
            f.write(b"junk")
        with self.assertRaises(ValueError):
            self.resume()
        self.assertTrue(self.j.path.read_bytes().endswith(b"junk"))

    def test_changed_count_damaged_row_overwrite_and_wrong_slot(self):
        intent = self.j.begin("first", VERSIONS)
        self.j.finish({**intent, **c.interrupted()})
        with self.assertRaises(ValueError):
            c.Journal(self.directory, 1, c.schedule(8, 1), True)
        with self.assertRaises(ValueError):
            c.Journal(self.directory, 1, self.kinds, False)
        row = self.j.rows[0]
        for change in ({"fault_id": 2}, {"seed": 4}, {"class": "unknown"}, {"endpoints_ms_host": {}},
                       {"outcome": "maybe"}):
            self.j.path.write_text(json.dumps({**row, **change}) + "\n")
            with self.assertRaises(ValueError):
                self.resume()

    def test_resume_recovers_bite_and_host_endpoints_from_durable_log(self):
        kinds = ["hang", "overrun", "crash", "stall"]
        j = c.Journal(self.directory, 2, kinds, False)
        d = self.directory / "flight"
        d.mkdir()
        with (d / "events.jsonl").open("wb") as f:
            f.write(b"earlier session records\n")
            intent = j.begin(d.name, VERSIONS, 4, f.tell())
            c.atomic_json(j.pending, {**intent, "t_command_host_ns": T})
            for e in process("hang") + [event("qmp", "WATCHDOG", 2 * S)]:
                f.write(json.dumps(e).encode() + b"\n")
            f.write(b'{"partial"')
        row, = c.Journal(self.directory, 2, kinds, True).rows
        self.assertEqual(row["outcome"], "fail")
        self.assertTrue(row["escalated_to_a_bite"])
        self.assertEqual(row["endpoints_ms_host"]["recovery"], 109)
        self.assertFalse(row["checks"]["uninterrupted_observation"])


class LiveLoop(unittest.TestCase):
    """Drive the real journal and observation loop with a virtual host clock and a serial send spy."""

    def observe(self, kind, events, guest_back, abort=False):
        with tempfile.TemporaryDirectory() as tmp:
            journal = c.Journal(Path(tmp), 1, [kind] * 4, False)
            clock = [T]
            console = Mock()
            run = c.Campaign(SimpleNamespace(console=console), c.EventLog(Path(tmp) / "log"), None, "session")
            run.pid = 4
            run.wait_ready = Mock()
            def poll():
                now = clock[0]
                if events:
                    run.records = [r for r in events if r["t_mono_ns"] <= now]
                if now >= T + guest_back:
                    run.hover.update(pose(now - T))
                    run.console.deadline = now + c.RETURN_LIMIT
            run.poll = poll
            def advance(_seconds):
                clock[0] += 100 * MS
            with patch.object(c.time, "monotonic_ns", side_effect=lambda: clock[0]), \
                    patch.object(c.time, "sleep", side_effect=advance), redirect_stdout(io.StringIO()):
                if abort:
                    with self.assertRaises(c.GuestUnavailable):
                        run.run_fault(journal, VERSIONS)
                else:
                    run.run_fault(journal, VERSIONS)
            console.send.assert_called_once_with(c.fault_command(kind, 1) + "\n")
            self.assertEqual(len(journal.rows), 1)
            return journal.rows[0], clock[0] - T

    def test_success_waits_five_seconds_after_recovered(self):
        r, elapsed = self.observe("crash", process("crash"), 0)
        self.assertEqual(r["outcome"], "pass")
        self.assertGreaterEqual(elapsed, 5 * S + 120 * MS)
        self.assertLess(elapsed, 6 * S)

    def test_missing_expected_outcome_times_out_and_next_slot_is_allowed(self):
        for kind, seconds in [("crash", 30), ("overrun", 30), ("stall", 120)]:
            r, elapsed = self.observe(kind, [], 0)
            self.assertEqual(r["outcome"], "fail")
            self.assertEqual(elapsed, seconds * S)

    def test_late_return_keeps_failure_and_gets_spacing(self):
        r, elapsed = self.observe("stall", [], 299 * S)
        self.assertEqual(r["outcome"], "fail")
        self.assertEqual(elapsed, 304 * S)

    def test_guest_return_deadline_commits_failure_before_stopping(self):
        r, elapsed = self.observe("hang", [], 301 * S, abort=True)
        self.assertEqual(r["outcome"], "fail")
        self.assertEqual(elapsed, 300 * S)

    def test_unexpected_reset_split_boot_banner_and_live_guest_off_target(self):
        console = Mock()
        console.buf = bytearray(b"Startup com")
        console.lock = threading.Lock()
        console.size.side_effect = lambda: len(console.buf)
        console.time_of.return_value = T + 299 * S
        guest = Mock(console=console)
        log = Mock()
        run = c.Campaign(guest, log, Mock(poll=lambda: None), "test")
        run.mark = 0
        run.start_window(T)
        run.pid = 4
        log.take.return_value = [event("qmp", "RESET", S)]
        run.poll()
        self.assertIsNone(run.pid)
        guest.bring_up.assert_not_called()
        console.buf.extend(b"plete\n")
        log.take.return_value = []
        run.poll()
        log.take.return_value = [event("flightctl", "START", 301 * S, pid=5),
                                 event("sim-bridge", "STATS", 301 * S, fresh_cmds=100)]
        run.poll()
        guest.bring_up.assert_called_once_with("1")
        guest.start_fc.assert_called_once_with("1")
        self.assertEqual(run.pid, 5)
        self.assertGreater(console.deadline, T + 301 * S)
        self.assertFalse(run.hover.ready(T + 301 * S, T))


class ResultsFiles(unittest.TestCase):
    def test_partial_run_then_resume_then_rebuild_without_a_vm(self):
        def attempt(journal, versions):
            intent = journal.begin("test", versions)
            journal.finish({**intent, **c.interrupted()})
            if intent["fault_id"] == 2:
                raise c.GuestUnavailable

        args = SimpleNamespace(n=4, seed=12, sdp_version="test", resume=False)
        fake = SimpleNamespace(run_fault=attempt)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
                patch.object(c, "campaign_lock", side_effect=lambda raw: nullcontext()), \
                patch.object(c, "installed_versions", return_value=VERSIONS) as versions, \
                patch.object(c, "live_session", side_effect=lambda *args: nullcontext(fake)) as vm:
            results = Path(tmp)
            path = results / "campaign-4.json"
            self.assertEqual(c.execute(args, results), 1)
            partial = json.loads(path.read_bytes())
            self.assertEqual(partial["n"], 2)
            self.assertFalse(partial["complete"])
            args.resume = True
            self.assertEqual(c.execute(args, results), 1)
            complete = json.loads(path.read_bytes())
            self.assertTrue(complete["complete"])
            self.assertIsNone(complete["aborted"])
            self.assertEqual(complete["outcomes"]["fail"], 4)
            path.unlink()
            self.assertEqual(c.execute(args, results), 1)
            self.assertEqual(json.loads(path.read_bytes()), complete)
            self.assertEqual(vm.call_count, 2)
            self.assertEqual(versions.call_count, 2)
            self.assertEqual(len((results / "raw/campaign-12.jsonl").read_bytes().splitlines()), 4)

class Features(unittest.TestCase):
    def test_extra_flightctl_options_reach_every_start(self):
        guest = Mock()
        guest.console.size.return_value = 0
        for fc_args in ("", "-F"):
            run = c.Campaign(guest, Mock(), Mock(), "s", fc_args)
            run.startup()
            run.startup()
            extra = (fc_args,) if fc_args else ()
            self.assertEqual(guest.start_fc.call_args_list[-2:], [unittest.mock.call("1", *extra),
                                                                  unittest.mock.call("2", *extra)])


class SimulatorShutdown(unittest.TestCase):
    def test_bridge_views_are_released_before_the_shared_memory_closes(self):
        closed = []

        class Bridge:
            def __init__(self, mm):
                self.view = memoryview(mm)

            def release(self):
                self.view.release()
                closed.append("bridge")

        def open_shm_file(path):
            f = open(path, "r+b")
            return f, mmap.mmap(f.fileno(), 0)

        def run(*_args, **_kwargs):
            raise KeyboardInterrupt

        sb = SimpleNamespace(events=[], cmd_ages=[], steps=0, _trace=[], run=run, close=lambda: None)
        sim = SimpleNamespace(
            open_shm_file=open_shm_file, abi=SimpleNamespace(Bridge=Bridge),
            qmp_watch=SimpleNamespace(QmpClient=lambda s: Mock(), connect=lambda *a, **k: None),
            plant_mod=SimpleNamespace(QuadPlant=lambda: SimpleNamespace(dt=0.002)),
            SimBridge=lambda *a, **k: sb, STEP_TRACE_COLUMNS=())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"sim_bridge": sim}), \
                patch.object(sys, "path", list(sys.path)):
            shm = Path(tmp) / "shm"
            shm.write_bytes(bytes(4096))
            c.simulate(str(shm), "qmp", Path(tmp) / "events.jsonl", 0)
        self.assertEqual(closed, ["bridge"])


if __name__ == "__main__":
    unittest.main()
