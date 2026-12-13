#!/usr/bin/env python3
"""Write the pre-check's dummy 8 -> 16 -> 1 MLP (fixed pseudo-random weights). Usage: dummy_model.py OUT.onnx
Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import onnx_writer


def layers(seed: int = 1):
    rng = random.Random(seed)
    return [([[rng.uniform(-1, 1) for _ in range(n_in)] for _ in range(n_out)],
             [rng.uniform(-1, 1) for _ in range(n_out)]) for n_in, n_out in ((8, 16), (16, 1))]


if __name__ == "__main__":
    Path(sys.argv[1]).write_bytes(onnx_writer.mlp(layers(), "dummy"))
