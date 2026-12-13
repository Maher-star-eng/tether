"""Scores of SOFIE-03: window AUC, warning precision, fault recall, lead time.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

from typing import Any

import numpy as np

SEC = 1_000_000_000
FOLLOWED_WITHIN_NS = 2 * SEC


def auc(y: np.ndarray, p: np.ndarray) -> float:
    """Area under the ROC curve by ranks, ties sharing their mean rank."""
    y, p = np.asarray(y).astype(bool), np.asarray(p, np.float64)
    n1, n0 = int(y.sum()), int((~y).sum())
    if not n1 or not n0:
        return float("nan")
    order = np.argsort(p, kind="mergesort")
    ranks = np.empty(len(p))
    ranks[order] = np.arange(1, len(p) + 1)
    _, inv, counts = np.unique(p, return_inverse=True, return_counts=True)
    sums = np.zeros(len(counts))
    np.add.at(sums, inv, ranks)
    ranks = (sums / counts)[inv]
    return float((ranks[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def f1_threshold(y: np.ndarray, p: np.ndarray) -> float:
    """The threshold (p >= threshold is positive) with the best window F1; midpoint to the next lower score."""
    y, p = np.asarray(y).astype(np.int64), np.asarray(p, np.float64)
    order = np.argsort(-p, kind="mergesort")
    tp = np.cumsum(y[order])
    n = np.arange(1, len(p) + 1)
    f1 = 2 * tp / (n + max(int(y.sum()), 1))
    s = p[order]
    last_of_value = np.append(s[1:] != s[:-1], True)  # a threshold cannot split equal scores
    f1 = np.where(last_of_value, f1, -1.0)
    i = int(np.argmax(f1))
    return float((s[i] + s[i + 1]) / 2) if i + 1 < len(s) else float(s[i])


def warnings(t: np.ndarray, p: np.ndarray, threshold: float, gap_ns: int = SEC // 10) -> list[tuple[int, int]]:
    """Runs of windows at or above the threshold as (start, end); a pause over gap_ns starts a new warning."""
    runs: list[list[int]] = []
    open_run = False
    for ti, pi in zip(t.tolist(), np.asarray(p).tolist()):
        if pi >= threshold:
            if open_run and ti - runs[-1][1] <= gap_ns:
                runs[-1][1] = ti
            else:
                runs.append([ti, ti])
            open_run = True
        else:
            open_run = False
    return [(a, b) for a, b in runs]


def event_scores(t: np.ndarray, p: np.ndarray, threshold: float, faults: list[dict[str, Any]]) -> dict[str, Any]:
    runs = warnings(t, p, threshold)
    detections = [f["detection"] for f in faults]
    good = [r for r in runs if any(r[0] <= d <= r[1] + FOLLOWED_WITHIN_NS for d in detections)]
    per_class: dict[str, dict[str, Any]] = {}
    leads: list[float] = []
    for f in faults:
        c = per_class.setdefault(f["kind"], {"faults": 0, "warned": 0, "lead_ms": []})
        c["faults"] += 1
        inside = [r for r in runs if r[1] >= f["onset"] and r[0] < f["detection"]]
        if inside:
            lead = (f["detection"] - max(inside[0][0], f["onset"])) / 1e6
            c["warned"] += 1
            c["lead_ms"].append(lead)
            leads.append(lead)
    for c in per_class.values():
        values = c.pop("lead_ms")
        c["median_lead_ms"] = float(np.median(values)) if values else None
        c["recall"] = c["warned"] / c["faults"]
    warned = sum(c["warned"] for c in per_class.values())
    return {"warnings": len(runs), "warnings_followed_by_a_detection": len(good),
            "precision": len(good) / len(runs) if runs else None,
            "deadline_miss_faults": len(faults), "faults_warned": warned,
            "recall": warned / len(faults) if faults else None,
            "median_lead_ms": float(np.median(leads)) if leads else None, "per_class": per_class}
