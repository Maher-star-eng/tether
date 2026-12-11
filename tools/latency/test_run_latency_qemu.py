"""Offline tests of the LAT-01 command, parsing and pass rules."""
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
import unittest

import run_latency_qemu as r


def good(cond, **kw):
    return {"tool": "tether-latency", "samples": 60000, "period_us": 1000,
            "cpu": r.PIN_CPU if cond["pinned"] else -1,
            "stress_threads": r.GUEST_STRESS_THREADS if cond["load"] == "guest_stress" else 0, **kw}


class Conditions(unittest.TestCase):
    def test_six_conditions_cover_load_and_pinning(self):
        self.assertEqual(len(r.CONDITIONS), 6)
        self.assertEqual({(c["load"], c["pinned"]) for c in r.CONDITIONS},
                         {(l, p) for l in ("idle", "host_stress", "guest_stress") for p in (False, True)})

    def test_commands(self):
        by = {c["name"]: r.tool_command(c) for c in r.CONDITIONS}
        self.assertEqual(by["idle_unpinned"], "./tether-latency -p 1000 -d 60 -P 100")
        self.assertIn(" -c 1", by["idle_pinned"])
        self.assertNotIn(" -c ", by["host_stress_unpinned"])
        self.assertIn(" -s 4 -S 10", by["guest_stress_unpinned"])
        self.assertNotIn(" -s ", by["host_stress_pinned"])


class RulesAsWritten(unittest.TestCase):
    def test_constants_match_lat_01(self):
        self.assertEqual((r.SECONDS, r.MIN_SAMPLES, r.PIN_CPU, r.GUEST_STRESS_THREADS, r.HOST_STRESS_PROCESSES),
                         (60, 59_000, 1, 4, 20))


class Parsing(unittest.TestCase):
    def test_the_json_line_is_found_among_noise(self):
        text = 'noise\n{"tool":"tether-latency","samples":3}\n# prompt'
        self.assertEqual(r.json_line(text), {"tool": "tether-latency", "samples": 3})

    def test_missing_or_broken_line(self):
        self.assertIsNone(r.json_line("nothing"))
        self.assertIsNone(r.json_line('{"tool":"tether-latency", broken'))
        self.assertIsNone(r.json_line('{"tool":"clock-tick"}'))


class Checks(unittest.TestCase):
    def test_every_condition_passes_with_a_good_result(self):
        for c in r.CONDITIONS:
            self.assertTrue(all(r.check_condition(c, good(c)).values()), c["name"])

    def test_each_clause_fails_past_its_limit(self):
        c = r.CONDITIONS[0]
        self.assertFalse(r.check_condition(c, None)["reported"])
        self.assertTrue(r.check_condition(c, good(c, samples=r.MIN_SAMPLES))[f"at_least_{r.MIN_SAMPLES}_samples"])
        self.assertFalse(r.check_condition(c, good(c, samples=r.MIN_SAMPLES - 1))[f"at_least_{r.MIN_SAMPLES}_samples"])
        self.assertFalse(r.check_condition(c, good(c, period_us=500))["period_1000_us"])
        self.assertFalse(r.check_condition(c, good(c, cpu=1))["pinning_as_asked"])
        pinned = [x for x in r.CONDITIONS if x["pinned"]][0]
        self.assertFalse(r.check_condition(pinned, good(pinned, cpu=-1))["pinning_as_asked"])
        gs = [x for x in r.CONDITIONS if x["load"] == "guest_stress"][0]
        self.assertFalse(r.check_condition(gs, good(gs, stress_threads=0))["guest_stress_as_asked"])
        self.assertFalse(r.check_condition(c, good(c, stress_threads=4))["guest_stress_as_asked"])

    def test_summary_needs_all_six_to_pass(self):
        rows = [{"outcome": "pass", "result": {"over_100ms": 0}} for _ in r.CONDITIONS]
        self.assertTrue(r.summarize(rows)["pass"])
        self.assertFalse(r.summarize(rows[:-1])["pass"])
        rows[2] = {"outcome": "fail", "result": None}
        self.assertFalse(r.summarize(rows)["pass"])
        self.assertEqual(r.summarize(rows)["passed"], 5)

    def test_over_100_ms_samples_are_totalled(self):
        rows = [{"outcome": "pass", "result": {"over_100ms": 2}}, {"outcome": "pass", "result": {"over_100ms": 3}}]
        self.assertEqual(r.summarize(rows)["over_100ms_total"], 5)


if __name__ == "__main__":
    unittest.main()
