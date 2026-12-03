# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""Host test of dsummary.h (frame-delta summary) and of the phase-slip rule in run_b.py.

Compiles dsummary.h with the host C compiler (CC, set by scripts/test-host.sh); skips without one.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import run_b

HERE = Path(__file__).resolve().parent
CC = os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
B, N = 255, 254  # D_BUSY, D_NONE in dsummary.h

PROGRAM = r"""
#include <stdio.h>
#include <stdlib.h>
#include "dsummary.h"
int main(int argc, char **argv)
{
    uint8_t d[64];
    int n = argc - 1;
    for (int i = 0; i < n; i++) d[i] = (uint8_t)atoi(argv[i + 1]);
    struct d_summary s;
    summarise_d(d, (uint64_t)n, &s);
    printf("%llu %llu %llu %llu %llu %llu %llu %llu %llu\n",
           (unsigned long long)s.hist[0], (unsigned long long)s.hist[1], (unsigned long long)s.hist[2],
           (unsigned long long)s.hist[3], (unsigned long long)s.hist[4], (unsigned long long)s.busy,
           (unsigned long long)s.none, (unsigned long long)s.skips,
           (unsigned long long)s.skips_next_to_repeat);
    return 0;
}
"""


@unittest.skipUnless(CC, "no host C compiler")
class DeltaSummary(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = Path(cls.tmp.name) / "dsum.c"
        src.write_text(PROGRAM)
        cls.exe = Path(cls.tmp.name) / "dsum"
        subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{HERE}", "-o", str(cls.exe),
                        str(src)], check=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def summary(self, deltas: list[int]) -> list[int]:
        out = subprocess.run([str(self.exe), *map(str, deltas)], check=True, capture_output=True, text=True)
        return [int(v) for v in out.stdout.split()]  # h0 h1 h2 h3 h4+ busy none skips next_to_repeat

    def test_histogram_and_markers(self) -> None:
        self.assertEqual(self.summary([N, 1, 0, 2, 3, 4, 9, B]), [1, 1, 1, 1, 2, 1, 1, 4, 1])

    def test_repeat_before_or_after_counts(self) -> None:
        self.assertEqual(self.summary([0, 2, 1, 2, 0])[-2:], [2, 2])

    def test_isolated_skip_and_busy_neighbour_do_not_count(self) -> None:
        self.assertEqual(self.summary([1, 2, 1, B, 2, 1])[-2:], [2, 0])

    def test_skip_at_both_ends(self) -> None:
        self.assertEqual(self.summary([2, 0, 1, 1, 0, 2])[-2:], [2, 2])


class PhaseSlipRule(unittest.TestCase):
    def rule(self, skips: int, next_to_repeat: int) -> str:
        guest = {"d_hist": {"0": 10, "1": 80, "2": skips, "3": 0, "ge4": 0},
                 "skip_cycles": skips, "skip_cycles_next_to_repeat": next_to_repeat}
        return run_b.phase_slip(guest)["verdict"]

    def test_threshold_is_at_least_90_percent(self) -> None:
        self.assertEqual(self.rule(10, 9), "CONFIRMED")
        self.assertEqual(self.rule(1000, 899), "REJECTED")
        self.assertEqual(self.rule(1000, 900), "CONFIRMED")

    def test_no_skips_is_not_testable(self) -> None:
        self.assertTrue(self.rule(0, 0).startswith("NOT TESTABLE"))


if __name__ == "__main__":
    unittest.main()
