#!/usr/bin/env python3
"""Score the fixed model and the baseline on the held-out campaign (SOFIE-03).

Usage: evaluate.py TEST_EVENTS.jsonl MODEL_DIR OUT.json
Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dataset
import score
import train

AUC_MIN = 0.7


def evaluate(d: dict, model: dict) -> dict:
    layers = [(np.asarray(l["w"], np.float32), np.asarray(l["b"], np.float32)) for l in model["layers"]]
    p = train.forward(layers, d["x"])
    cpu = d["x"][:, dataset.NAMES.index("cpu_permille")]
    use, y = d["use"], d["y"]
    out = {}
    for name, values, threshold in (("mlp", p, model["threshold"]),
                                    ("baseline_cpu_threshold", cpu, model["baseline_cpu_permille_threshold"])):
        out[name] = {"window_auc": score.auc(y[use], values[use]), "threshold": float(threshold),
                     **score.event_scores(d["t"][use], values[use], threshold, d["faults"])}
    # per class, descriptive only: how many windows each fault leaves before its detection, and their AUC
    classes: dict = {}
    for f in d["faults"]:
        inside = (d["t"] >= f["onset"]) & (d["t"] < f["detection"])
        c = classes.setdefault(f["kind"], {"faults": 0, "faults_with_no_window": 0, "windows": 0,
                                           "detection_ms": [], "mask": np.zeros(len(y), bool)})
        c["faults"] += 1
        c["faults_with_no_window"] += int(not inside.any())
        c["windows"] += int(inside.sum())
        c["detection_ms"].append((f["detection"] - f["onset"]) / 1e6)
        c["mask"] |= inside
    for c in classes.values():
        pick = use & (c.pop("mask") | (y == 0))
        c["median_onset_to_detection_ms"] = float(np.median(c.pop("detection_ms")))
        for name, values in (("mlp", p), ("baseline", cpu)):
            auc = score.auc(y[pick], values[pick])
            c[f"{name}_window_auc"] = None if auc != auc else auc
    return {"windows_used": int(use.sum()), "positive_windows": int(y[use].sum()), **out, "by_class": classes,
            "keep": bool(out["mlp"]["window_auc"] >= AUC_MIN)}


def main(argv: list[str]) -> int:
    events, model_dir, out = Path(argv[0]), Path(argv[1]), Path(argv[2])
    model = json.loads((model_dir / "model.json").read_text(encoding="utf-8"))
    d = dataset.build(dataset.read_events(events))
    result = {"label": "QEMU/KVM nested in WSL2", "rules": "docs/decisions.md SOFIE-03",
              "train": model["train"], "test": evaluate(d, model)}
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["test"], indent=1))
    return 0 if result["test"]["keep"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
