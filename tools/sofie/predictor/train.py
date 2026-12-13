#!/usr/bin/env python3
"""Train the 12->16->1 deadline-miss predictor in numpy and write it as ONNX (SOFIE-03).

Usage: train.py TRAIN_EVENTS.jsonl OUT_DIR     writes OUT_DIR/predictor.onnx and OUT_DIR/model.json
Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import dataset
import onnx_writer
import score

HIDDEN = 16
SEED = 1
EPOCHS = 40
BATCH = 512
LR = 0.01


def forward(layers, x):
    (w0, b0), (w1, b1) = layers
    h = np.maximum(x @ w0.T + b0, 0)
    return 1 / (1 + np.exp(-np.clip(h @ w1.T + b1, -40, 40)))[:, 0]


def fit(x: np.ndarray, y: np.ndarray):
    """Weighted binary cross-entropy with Adam; returns layers that take raw (unscaled) features."""
    rng = np.random.default_rng(SEED)
    mean, std = x.mean(0), x.std(0)
    std[std < 1e-9] = 1.0
    z = (x - mean) / std
    pos_weight = max((y == 0).sum() / max((y == 1).sum(), 1), 1.0)
    params = [rng.normal(0, np.sqrt(2 / z.shape[1]), (HIDDEN, z.shape[1])), np.zeros(HIDDEN),
              rng.normal(0, np.sqrt(1 / HIDDEN), (1, HIDDEN)), np.zeros(1)]
    m = [np.zeros_like(p) for p in params]
    v = [np.zeros_like(p) for p in params]
    step = 0
    for _ in range(EPOCHS):
        order = rng.permutation(len(z))
        for i in range(0, len(z), BATCH):
            idx = order[i:i + BATCH]
            xb, yb = z[idx], y[idx]
            w0, b0, w1, b1 = params
            a = xb @ w0.T + b0
            h = np.maximum(a, 0)
            p = 1 / (1 + np.exp(-np.clip(h @ w1.T + b1, -40, 40)))[:, 0]
            weight = np.where(yb == 1, pos_weight, 1.0)
            g = (weight * (p - yb) / weight.sum())[:, None]
            gh = (g @ w1) * (a > 0)
            grads = [gh.T @ xb, gh.sum(0), g.T @ h, g.sum(0)]
            step += 1
            for k, grad in enumerate(grads):
                m[k] = 0.9 * m[k] + 0.1 * grad
                v[k] = 0.999 * v[k] + 0.001 * grad * grad
                params[k] = params[k] - LR * (m[k] / (1 - 0.9 ** step)) / (np.sqrt(v[k] / (1 - 0.999 ** step)) + 1e-8)
    w0, b0, w1, b1 = params
    w0_raw = w0 / std
    b0_raw = b0 - w0 @ (mean / std)
    return [(w0_raw.astype(np.float32), b0_raw.astype(np.float32)), (w1.astype(np.float32), b1.astype(np.float32))]


def main(argv: list[str]) -> int:
    events, out = Path(argv[0]), Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    d = dataset.build(dataset.read_events(events))
    x, y = d["x"][d["use"]], d["y"][d["use"]]
    print(f"windows {len(d['y'])}, used {len(y)}, positive {int(y.sum())}, deadline-miss faults {len(d['faults'])}")
    if not y.sum():
        print("no positive windows: nothing to train")
        return 1
    layers = fit(x.astype(np.float64), y)
    p = forward(layers, x)
    cpu = x[:, dataset.NAMES.index("cpu_permille")]
    model = {"features": list(dataset.NAMES), "threshold": score.f1_threshold(y, p),
             "baseline_cpu_permille_threshold": score.f1_threshold(y, cpu),
             "train": {"windows_used": int(len(y)), "positive": int(y.sum()), "auc": score.auc(y, p),
                       "baseline_auc": score.auc(y, cpu)},
             "layers": [{"w": w.tolist(), "b": b.tolist()} for w, b in layers]}
    (out / "model.json").write_text(json.dumps(model, indent=1) + "\n", encoding="utf-8")
    (out / "predictor.onnx").write_bytes(onnx_writer.mlp([(w.tolist(), b.tolist()) for w, b in layers], "predictor"))
    print(f"train AUC {model['train']['auc']:.4f} (cpu threshold baseline {model['train']['baseline_auc']:.4f}), "
          f"threshold {model['threshold']:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
