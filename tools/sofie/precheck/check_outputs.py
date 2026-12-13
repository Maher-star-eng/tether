#!/usr/bin/env python3
"""Compare the compiled header's outputs with a numpy forward pass of the same dummy model.

Usage: check_outputs.py MODEL.onnx-weights-seed PROGRAM   (the seed must be the one dummy_model.py used: 1)
Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
import subprocess
import sys

import numpy as np

import dummy_model

layers = dummy_model.layers(int(sys.argv[1]))
rng = np.random.default_rng(0)
xs = rng.uniform(-2, 2, size=(100, 8)).astype(np.float32)
a = xs
for i, (w, b) in enumerate(layers):
    a = a @ np.asarray(w, np.float32).T + np.asarray(b, np.float32)
    a = np.maximum(a, 0) if i < len(layers) - 1 else 1 / (1 + np.exp(-a))
inp = "".join(" ".join(f"{v:.9g}" for v in row) + "\n" for row in xs)
out = subprocess.run([sys.argv[2]], input=inp, capture_output=True, text=True, check=True).stdout.split()
err = float(np.max(np.abs(np.asarray(out, np.float64) - a[:, 0])))
print(f"{len(out)} outputs, largest difference from numpy {err:.3g}")
sys.exit(0 if len(out) == len(xs) and err < 1e-5 else 1)
