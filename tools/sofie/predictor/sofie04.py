#!/usr/bin/env python3
"""SOFIE-04: warn of faults that build up. Train the 24->16->1 model and score it against two baselines.

Usage: sofie04.py train TRAIN_EVENTS.jsonl MODEL.json
       sofie04.py eval HELD_OUT_EVENTS.jsonl MODEL.json OUT.json
The rules are docs/decisions.md SOFIE-04 and were fixed before any data.
Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dataset
import score
import train

CPU_THRESHOLD_SOFIE03 = 226.0  # model.json baseline_cpu_permille_threshold
WINDOW_S = 0.010
NEW_CLASSES = ("creep-overrun", "creep-stall")
METHODS = ("mlp", "baseline_cpu_threshold", "baseline_cpu_slope")


def values(x: np.ndarray, model: dict) -> dict[str, np.ndarray]:
    layers = [(np.asarray(l["w"], np.float32), np.asarray(l["b"], np.float32)) for l in model["layers"]]
    return {"mlp": train.forward(layers, x),
            "baseline_cpu_threshold": x[:, dataset.SLOPE_NAMES.index("cpu_permille")],
            "baseline_cpu_slope": x[:, dataset.SLOPE_NAMES.index("slope5_cpu_permille")]}


def fit(records: list[dict[str, Any]]) -> dict[str, Any]:
    d = dataset.build(records, slopes=True)
    x, y = d["x"][d["use"]], d["y"][d["use"]]
    if not y.sum():
        raise ValueError("no positive windows: nothing to train")
    layers = train.fit(x.astype(np.float64), y)
    model = {"features": list(dataset.SLOPE_NAMES), "layers": [{"w": w.tolist(), "b": b.tolist()} for w, b in layers]}
    v = values(x, model)
    model["thresholds"] = {"mlp": score.f1_threshold(y, v["mlp"]),
                           "baseline_cpu_threshold": CPU_THRESHOLD_SOFIE03,
                           "baseline_cpu_slope": score.f1_threshold(y, v["baseline_cpu_slope"])}
    model["threshold"] = model["thresholds"]["mlp"]  # build_header.sh reads this one
    model["train"] = {"windows_used": int(len(y)), "positive": int(y.sum()), "faults": len(d["faults"]),
                      "window_auc": {m: score.auc(y, v[m]) for m in METHODS}}
    return model


def warning_scores(t: np.ndarray, p: np.ndarray, threshold: float, faults: list[dict[str, Any]],
                   normal_windows: int) -> dict[str, Any]:
    """A warning is true if it starts while a fault is building (onset <= start < detection), else false.

    A fault's lead is its detection minus the first warning seen at or after its onset; 0 if it had none."""
    runs = score.warnings(t, p, threshold)
    true = [r for r in runs if any(f["onset"] <= r[0] < f["detection"] for f in faults)]
    per_class: dict[str, dict[str, Any]] = {}
    over_kicker: dict[str, list[float]] = {}
    for f in faults:
        c = per_class.setdefault(f["kind"], {"faults": 0, "warned": 0, "lead": []})
        inside = [r for r in runs if r[1] >= f["onset"] and r[0] < f["detection"]]
        c["faults"] += 1
        c["warned"] += int(bool(inside))
        c["lead"].append((f["detection"] - max(inside[0][0], f["onset"])) / 1e6 if inside else 0.0)
        if f.get("kicker") is not None:  # creep stalls: the kicker may see it before the watchdog does
            first = max(inside[0][0], f["onset"]) if inside else None
            over_kicker.setdefault(f["kind"], []).append(
                (f["kicker"] - first) / 1e6 if first is not None and first < f["kicker"] else 0.0)
    pooled = [ms for k in NEW_CLASSES for ms in per_class.get(k, {}).get("lead", [])]
    for kind, c in per_class.items():
        if kind in over_kicker:
            c["faults_the_kicker_saw_first"] = len(over_kicker[kind])
            c["median_lead_over_kicker_ms"] = float(np.median(over_kicker[kind]))
        lead = c.pop("lead")
        warned = [ms for ms in lead if ms > 0]
        c["recall"] = c["warned"] / c["faults"]
        c["median_lead_ms"] = float(np.median(lead))
        c["median_lead_ms_of_the_warned"] = float(np.median(warned)) if warned else None
    hours = normal_windows * WINDOW_S / 3600
    return {"warnings": len(runs), "true_warnings": len(true),
            "precision": len(true) / len(runs) if runs else None,
            "false_warnings": len(runs) - len(true), "normal_flight_hours": hours,
            "false_warnings_per_hour": (len(runs) - len(true)) / hours if hours else None,
            "creep_median_lead_ms": float(np.median(pooled)) if pooled else None, "per_class": per_class}


def better(results: dict[str, dict[str, Any]]) -> bool:
    """SOFIE-04: a longer median lead on the creep faults than both baselines, with no more false warnings."""
    mlp = results["mlp"]
    return all(mlp["creep_median_lead_ms"] > results[b]["creep_median_lead_ms"]
               and mlp["false_warnings"] <= results[b]["false_warnings"] for b in METHODS[1:])


def evaluate(records: list[dict[str, Any]], model: dict) -> dict[str, Any]:
    d = dataset.build(records, slopes=True)
    use, y, t = d["use"], d["y"], d["t"]
    v = values(d["x"], model)
    normal = int((use & (y == 0)).sum())
    # the kicker's own verdict during a creep stall, if it gave one before the watchdog did
    kicks = sorted(r["t_mono_ns"] for r in records if r.get("src") == "kicker" and r.get("event") in ("HANG", "OVERRUN"))
    stalls = [f for f in d["faults"] if f["kind"] == "creep-stall"]
    for f in stalls:
        f["kicker"] = next((k for k in kicks if f["onset"] <= k < f["detection"]), None)
    out: dict[str, Any] = {"windows_used": int(use.sum()), "positive_windows": int(y[use].sum())}
    for m in METHODS:
        threshold = model["thresholds"][m]
        out[m] = {"threshold": float(threshold), "window_auc": score.auc(y[use], v[m][use]),
                  **warning_scores(t[use], v[m][use], threshold, d["faults"], normal)}
        for kind, c in out[m]["per_class"].items():
            mask = np.zeros(len(y), bool)
            for f in d["faults"]:
                if f["kind"] == kind:
                    mask |= (t >= f["onset"]) & (t < f["detection"])
            pick = use & (mask | (y == 0))
            auc = score.auc(y[pick], v[m][pick])
            c["window_auc"] = None if auc != auc else auc
    firsts = [(f["detection"] - f["kicker"]) / 1e6 for f in stalls if f["kicker"] is not None]
    out["creep_stall_kicker"] = {"faults": len(stalls), "detected_by_the_kicker_first": len(firsts),
                                 "median_ms_before_watchdog": float(np.median(firsts)) if firsts else None}
    out["mlp_better_than_both_baselines"] = better(out)
    return out


def main(argv: list[str]) -> int:
    records = dataset.read_events(Path(argv[1]))
    if argv[0] == "train":
        model = fit(records)
        Path(argv[2]).write_text(json.dumps(model, indent=1) + "\n", encoding="utf-8")
        print(json.dumps({"train": model["train"], "thresholds": model["thresholds"]}, indent=1))
        return 0
    if argv[0] != "eval":
        print(__doc__)
        return 2
    model = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
    result = {"label": "QEMU/KVM nested in WSL2", "rules": "docs/decisions.md SOFIE-04",
              "train": model["train"], "test": evaluate(records, model)}
    Path(argv[3]).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["test"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
