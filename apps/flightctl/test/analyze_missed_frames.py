#!/usr/bin/env python3
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""What the ESC's "missed frames" in FC-02 step 4 actually are (from the simulator's per-step trace).

The ESC counts a missed frame on every 1 ms host step in GUEST on which the newest guest command is at
least 2 ms old (host/sim/esc.py). That is a count of late commands in simulated time, not of lost frames.
This tool reads the per-step trace of host/sim/sim_bridge.py (--step-trace, one row per 1 ms host step; the
runner writes it with --sim-step-trace) and answers six questions, each with the clock it uses named:

  1. Frames never answered: host frames published after arming whose number never appears as the heartbeat
     of a command the host read (the DEVP-01 / GATE-01 measure), and how many commands the host never saw
     because the guest overwrote them first.
  2. How stale the command was on every missed step (whole ms, simulated time), and the longest.
  3. The interval between fresh commands on the host clock (whole ms), and in host steps.
  4. The command age in frames at acceptance (published frame minus the command's heartbeat).
  5. Do the misses cluster: episodes (misses less than 50 ms apart on the host clock count as one), their
     lengths and the spacing; also the same for "miss events" (one gap between two fresh commands longer
     than the command period), which is the unit a phase slip predicts.
  6. Host and guest stalls over 100 ms (EVID-02), flagged, never excluded.

Phase-slip prediction. Two 1 ms grids with different rates, the guest's poll tick (guest clock) and the
host's step (host clock), pass through each other once per beat; with the relative rate difference e measured
from the commands' own stamps (guest clock against host clock) one beat lasts 1 ms / |e| of host time. If every
beat shifts one command by one host step, there is one 3 ms gap (one missed step) per beat, so the prediction
is |e| x 1000 miss events per second, |e| x 100 % missed steps and a spacing of 1 ms / |e|. The tool prints the
prediction next to what was observed; it does not decide.

Usage (WSL, in the repository):
  python3 apps/flightctl/test/analyze_missed_frames.py --rerun results/raw/<rerun>.json \
      --into results/fc-sched-proof.json
adds the key "missed_frames_analysis" and leaves everything else in the file as it was.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from array import array
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
Record = dict[str, Any]

NS_MS = 1_000_000
EPISODE_GAP_MS = 50.0   # misses closer than this belong to one episode (the manager's rule)
STALL_MS = 100.0        # EVID-02
TAIL_ROWS = 6           # frames first seen in the last rows cannot have been answered before the run ended
FORMAT = "tether-step-trace-1"
KEY = "missed_frames_analysis"


# ---------------------------------------------------------------------------------------------------------
# Reading and small statistics (pure Python, so this runs without numpy)
# ---------------------------------------------------------------------------------------------------------
def read_trace(path: Path) -> tuple[Record, dict[str, list[int]]]:
    raw = Path(path).read_bytes()
    head, _, body = raw.partition(b"\n")
    meta = json.loads(head)
    if meta.get("format") != FORMAT:
        raise ValueError(f"{path}: not a {FORMAT} file")
    values: array[int] = array("q")
    values.frombytes(body)
    if meta["byteorder"] != sys.byteorder:
        values.byteswap()
    names = meta["columns"]
    rows = len(values) // len(names)
    if rows != meta["rows"] or len(values) != rows * len(names):
        raise ValueError(f"{path}: {len(values)} values do not make {meta['rows']} rows of {len(names)}")
    return meta, {name: values[k::len(names)].tolist() for k, name in enumerate(names)}


def pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..100) of an unsorted list."""
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, max(0, math.ceil(q / 100.0 * len(s)) - 1))]


def spread(values: list[float], digits: int = 3) -> Record:
    if not values:
        return {"n": 0}
    return {"n": len(values), "min": round(min(values), digits), "p10": round(pct(values, 10) or 0, digits),
            "p50": round(pct(values, 50) or 0, digits), "p90": round(pct(values, 90) or 0, digits),
            "max": round(max(values), digits), "mean": round(sum(values) / len(values), digits)}


def whole_ms_hist(values_ns: list[int], top: int = 5) -> dict[str, int]:
    """Histogram in whole ms (nearest), 0..top-1 and 'top+'; keys are always present."""
    out = {str(k): 0 for k in range(top)}
    out[f"{top}+"] = 0
    for v in values_ns:
        k = int(v / NS_MS + 0.5)
        out[str(k) if k < top else f"{top}+"] += 1
    return out


def int_hist(values: list[int], top: int) -> dict[str, int]:
    out = {str(k): 0 for k in range(top)}
    out[f"{top}+"] = 0
    out["<0"] = 0
    for v in values:
        if v < 0:
            out["<0"] += 1
        else:
            out[str(v) if v < top else f"{top}+"] += 1
    return out


def fit_line(xs: list[float], ys: list[float]) -> Record:
    """Least squares y = a + b x; the standard error of b from the residuals."""
    n = len(xs)
    if n < 3:
        return {"n": n}
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0.0:
        return {"n": n}
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    resid = [y - (a + b * x) for x, y in zip(xs, ys)]
    sd = math.sqrt(sum(r * r for r in resid) / (n - 2))
    return {"n": n, "slope": b, "slope_standard_error": sd / math.sqrt(sxx), "residual_sd": sd,
            "residual_max_abs": max(abs(r) for r in resid)}


# ---------------------------------------------------------------------------------------------------------
# The analysis of one trace
# ---------------------------------------------------------------------------------------------------------
def episodes_of(times_ns: list[int], gap_ms: float) -> list[list[int]]:
    """Group sorted times: a new episode starts when the gap to the previous time is at least gap_ms."""
    groups: list[list[int]] = []
    for t in times_ns:
        if groups and (t - groups[-1][-1]) < gap_ms * NS_MS:
            groups[-1].append(t)
        else:
            groups.append([t])
    return groups


def spacing_hist(spacings_ms: list[float]) -> dict[str, int]:
    out = {f"{lo}-{lo + 10}": 0 for lo in range(0, 100, 10)}
    out["100+"] = 0
    for s in spacings_ms:
        out[f"{int(s // 10) * 10}-{int(s // 10) * 10 + 10}" if s < 100 else "100+"] += 1
    return out


def analyse(meta: Record, c: dict[str, list[int]]) -> Record:
    n = len(c["step"])
    step_ns, every = int(meta["step_ns"]), int(meta["publish_every"])
    period_steps = every  # the ESC counts a miss when the command is at least `every` steps (ms) old
    t, sim, mode = c["t_host_start_ns"], c["sim_ns"], c["mode"]
    arm = next((i for i, m in enumerate(mode) if m == 1), None)
    if arm is None:
        return {"error": "the ESC never reached GUEST in this trace", "rows": n}
    after = n - arm  # the runner's measure: steps - the sim time of arming in ms
    missed_total = sum(c["missed"][arm:])
    left_guest = sum(1 for m in mode[arm:] if m != 1)
    fresh = [i for i in range(arm, n) if c["fresh"][i]]
    out: Record = {
        "trace_rows": n,
        "armed_at_step": arm,
        "armed_at_host_s_since_trace_start": round((t[arm] - t[0]) / 1e9, 3),
        "steps_after_arming": after,
        "rows_not_in_GUEST_after_arming": left_guest,
        "missed_frames": {"missed": missed_total, "steps_after_arming": after,
                          "percent": round(100.0 * missed_total / after, 3) if after else None},
        "fresh_commands_after_arming": len(fresh),
        "duration_after_arming_host_s": round((t[-1] - t[arm]) / 1e9, 3),
    }

    # -- 1. frames never answered -------------------------------------------------------------------------
    cur = [h // 2 for h in c["host_seq"]]  # the frame the host has published when it reads at this step
    first_seen: dict[int, int] = {}
    for i in range(arm, n):
        first_seen.setdefault(cur[i], i)
    frames = sorted(f for f, i in first_seen.items() if f > cur[arm] and i <= n - 1 - TAIL_ROWS)
    answered = {c["heartbeat"][i] for i in fresh}
    never = [f for f in frames if f not in answered]
    gs = [c["guest_seq"][i] for i in fresh]
    overwritten = sum(max(0, (b - a) // 2 - 1) for a, b in zip(gs, gs[1:]))  # guest_seq grows by 2 per command
    out["1_frames_never_answered"] = {
        "host_frames_after_arming": len(frames),
        "never_answered": len(never),
        "percent": round(100.0 * len(never) / len(frames), 3) if frames else None,
        "first_ones": [{"frame": f, "host_s_after_arming": round((t[first_seen[f]] - t[arm]) / 1e9, 3)}
                       for f in never[:10]],
        "commands_the_guest_overwrote_before_the_host_read_them": overwritten,
        "frames_not_counted_because_they_came_in_the_last_rows": TAIL_ROWS,
        "rule": "a host frame counts as answered if its number is the heartbeat of any command the host read",
    }

    # -- 2. stale age on every missed step ----------------------------------------------------------------
    missed_rows = [i for i in range(arm, n) if c["missed"][i]]
    stale_ms = [int(c["stale_ns"][i] / NS_MS + 0.5) for i in missed_rows]
    hist2: dict[str, int] = {}
    for s in stale_ms:
        hist2[str(s)] = hist2.get(str(s), 0) + 1
    out["2_stale_age_at_missed_steps"] = {
        "clock": "simulated time (1 ms per host step)",
        "missed_steps": len(missed_rows),
        "histogram_ms": dict(sorted(hist2.items(), key=lambda kv: int(kv[0]))),
        "longest_ms": max(stale_ms) if stale_ms else None,
    }

    # -- 3. interval between fresh commands ---------------------------------------------------------------
    d_host = [t[b] - t[a] for a, b in zip(fresh, fresh[1:])]
    d_steps = [b - a for a, b in zip(fresh, fresh[1:])]
    out["3_interval_between_fresh_commands"] = {
        "host_clock_whole_ms_histogram": whole_ms_hist(d_host),
        "host_steps_histogram": int_hist(d_steps, 5),
        "host_clock_us": {k: round(v, 1) for k, v in {
            "min": min(d_host) / 1e3, "p1": (pct(d_host, 1) or 0) / 1e3, "p50": (pct(d_host, 50) or 0) / 1e3,
            "p99": (pct(d_host, 99) or 0) / 1e3, "max": max(d_host) / 1e3,
            "mean": sum(d_host) / len(d_host) / 1e3}.items()} if d_host else {},
        "note": "whole ms by nearest rounding; the host steps are paced to 1 ms, so host ms and host steps agree "
                "unless the host was late and caught up",
    }

    # -- 4. command age in frames at acceptance -----------------------------------------------------------
    ages = [cur[i] - c["heartbeat"][i] for i in fresh]
    lat = [i - first_seen[c["heartbeat"][i]] for i in fresh if c["heartbeat"][i] in first_seen]
    out["4_command_age_in_frames_at_acceptance"] = {
        "histogram": int_hist(ages, 3),
        "max": max(ages) if ages else None,
        "definition": "published frame number when the host reads the command minus the command's heartbeat",
        "steps_from_frame_first_seen_to_its_command_read_histogram": int_hist(lat, 5),
    }

    # -- 5. clustering ------------------------------------------------------------------------------------
    mt = [t[i] for i in missed_rows]
    eps = episodes_of(mt, EPISODE_GAP_MS)
    starts = [e[0] for e in eps]
    ends = [e[-1] for e in eps]
    lengths = [len(e) for e in eps]
    length_hist: dict[str, int] = {}
    for ln in lengths:
        k = str(ln) if ln < 10 else "10+"
        length_hist[k] = length_hist.get(k, 0) + 1
    out["5_clustering"] = {
        "clock": "host clock",
        "episode_rule": f"misses less than {EPISODE_GAP_MS:g} ms apart count as one episode",
        "episodes": len(eps),
        "missed_steps_per_episode": spread([float(x) for x in lengths], 2),
        "missed_steps_per_episode_histogram": dict(sorted(length_hist.items(), key=lambda kv: int(kv[0].rstrip("+")))),
        "episode_duration_ms_first_to_last_miss": spread([(e[-1] - e[0]) / 1e6 for e in eps]),
        "spacing_between_episode_starts_ms": spread([(b - a) / 1e6 for a, b in zip(starts, starts[1:])]),
        "gap_from_episode_end_to_next_start_ms": spread([(b - a) / 1e6 for a, b in zip(ends, starts[1:])]),
    }
    # miss events: one gap between two fresh commands longer than the command period
    events = [(a, b) for a, b in zip(fresh, fresh[1:]) if b - a > period_steps]
    ev_t = [t[a + period_steps] for a, _ in events]  # host time of the first missed step of the event
    ev_sp = [(y - x) / 1e6 for x, y in zip(ev_t, ev_t[1:])]
    ev_steps = [(b - a) - period_steps for a, b in events]
    tail_missed = sum(c["missed"][fresh[-1] + 1:]) if fresh else 0
    near_late_host = 0
    host_dt = [t[i] - t[i - 1] for i in range(1, n)]  # host_dt[i-1]: time from step i-1 to step i
    for a, b in events:
        if any(host_dt[j - 1] > 1.5 * step_ns or host_dt[j - 1] < 0.5 * step_ns for j in range(max(1, a + 1), b + 1)):
            near_late_host += 1
    same, shorter, longer = 0, 0, 0
    for a, b in events:
        h = int((t[b] - t[a]) / NS_MS + 0.5)
        same += h == b - a
        shorter += h < b - a
        longer += h > b - a
    dur_s = (t[fresh[-1]] - t[fresh[0]]) / 1e9 if len(fresh) > 1 else 0.0
    out["5_clustering"]["miss_events"] = {
        "definition": "one gap between two consecutive fresh commands of more than the command period "
                      f"({period_steps} steps); a gap of d steps gives d - {period_steps} missed steps",
        "events": len(events),
        "missed_steps_in_events": sum(ev_steps),
        "missed_steps_after_the_last_fresh_command": tail_missed,
        "adds_up_to_the_simulators_count": sum(ev_steps) + tail_missed == missed_total,
        "missed_steps_per_event_histogram": {str(k): ev_steps.count(k) for k in sorted(set(ev_steps))},
        "events_per_second_host": round(len(events) / dur_s, 3) if dur_s else None,
        "spacing_ms_between_events_host": spread(ev_sp),
        "spacing_histogram_10ms_bins": spacing_hist(ev_sp),
        "gap_on_the_host_clock_in_whole_ms_equal_to_gap_in_steps": same,
        "gap_on_the_host_clock_shorter_than_in_steps": shorter,
        "gap_on_the_host_clock_longer_than_in_steps": longer,
        "events_with_a_late_or_catch_up_host_step_inside": near_late_host,
    }

    # -- 6. stalls and host pacing ------------------------------------------------------------------------
    stalls: list[Record] = []
    for i in range(1, n):
        if t[i] - t[i - 1] > STALL_MS * NS_MS:
            stalls.append({"source": "step_trace_host_step_gap", "clock": "host",
                           "host_s_after_arming": round((t[i - 1] - t[arm]) / 1e9, 3),
                           "gap_ms": round((t[i] - t[i - 1]) / 1e6, 1)})
    gst = [c["guest_mono_ns"][i] for i in fresh]
    for k, (a, b) in enumerate(zip(gst, gst[1:])):
        if b - a > STALL_MS * NS_MS:
            stalls.append({"source": "step_trace_guest_command_stamp_gap", "clock": "guest",
                           "host_s_after_arming": round((t[fresh[k]] - t[arm]) / 1e9, 3),
                           "gap_ms": round((b - a) / 1e6, 1),
                           "note": "a guest-side gap is not proof of a VM stall"})
    buckets = {"under_0.5_ms_(caught_up)": 0, "0.5_to_1.5_ms": 0, "1.5_to_2.5_ms": 0, "2.5_to_5_ms": 0,
               "over_5_ms": 0}
    for d in host_dt:
        ms = d / NS_MS
        key = ("under_0.5_ms_(caught_up)" if ms < 0.5 else "0.5_to_1.5_ms" if ms < 1.5 else
               "1.5_to_2.5_ms" if ms < 2.5 else "2.5_to_5_ms" if ms < 5 else "over_5_ms")
        buckets[key] += 1
    out["6_stalls_and_host_pacing"] = {
        "stalls_over_100_ms_in_the_trace": stalls,
        "host_step_interval_histogram": buckets,
        "longest_host_step_gap_ms": round(max(host_dt) / 1e6, 2) if host_dt else None,
        "longest_step_processing_ms": round(max(e - s for s, e in zip(t, c["t_host_end_ns"])) / 1e6, 3),
    }

    # -- clock rate and the phase-slip prediction ---------------------------------------------------------
    if len(fresh) > 10:
        x0, y0 = t[fresh[0]], c["guest_mono_ns"][fresh[0]]
        fit = fit_line([(t[i] - x0) / 1e9 for i in fresh], [(c["guest_mono_ns"][i] - y0) / 1e9 for i in fresh])
        e = fit["slope"] - 1.0
        out["clock_rate_guest_against_host"] = {
            "method": "least squares of the guest stamp in the commands against the host time of the step that read "
                      "them, over the fresh commands after arming",
            "guest_seconds_per_host_second": round(fit["slope"], 6),
            "relative_difference_e": round(e, 6),
            "percent": round(100.0 * e, 4),
            "slope_standard_error": fit["slope_standard_error"],
            "residual_sd_ms": round(fit["residual_sd"] * 1e3, 3),
            "residual_max_abs_ms": round(fit["residual_max_abs"] * 1e3, 3),
            "points": fit["n"],
        }
        if e != 0.0:
            beat_ms = step_ns / 1e6 / abs(e)
            predicted_rate = abs(e) * 1000.0 / (step_ns / 1e6)
            observed_rate = out["5_clustering"]["miss_events"]["events_per_second_host"]
            observed_sp = out["5_clustering"]["miss_events"]["spacing_ms_between_events_host"].get("p50")
            out["phase_slip_prediction"] = {
                "assumption": "the guest polls on its own 1 kHz tick and the host steps at 1 kHz; one beat of the two "
                              "grids moves one command by one host step, so one 3 ms gap (one missed step) per beat",
                "beat_period_ms_host": round(beat_ms, 2),
                "predicted_miss_events_per_second": round(predicted_rate, 2),
                "observed_miss_events_per_second": observed_rate,
                "observed_over_predicted_rate": round(observed_rate / predicted_rate, 3) if observed_rate else None,
                "predicted_missed_percent": round(100.0 * abs(e), 3),
                "observed_missed_percent": out["missed_frames"]["percent"],
                "predicted_spacing_ms": round(beat_ms, 2),
                "observed_median_spacing_ms": observed_sp,
                "observed_over_predicted_spacing": round(observed_sp / beat_ms, 3) if observed_sp else None,
                "host_clock_1ms_gaps_between_fresh_commands": out["3_interval_between_fresh_commands"][
                    "host_clock_whole_ms_histogram"]["1"],
                "host_clock_3ms_gaps_between_fresh_commands": out["3_interval_between_fresh_commands"][
                    "host_clock_whole_ms_histogram"]["3"],
                "note": "a beat that moves a command one step later makes a 3 ms gap and the wrap-around makes a "
                        "1 ms gap, so the 1 ms and 3 ms counts should be close",
            }
    return out


# ---------------------------------------------------------------------------------------------------------
# Command line: add the key to the results file
# ---------------------------------------------------------------------------------------------------------
def compact(text: str) -> str:
    return text.replace(str(REPO), "<repo>").replace(str(Path.home()), "~")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--rerun", required=True, help="the sched-proof JSON of the rerun (runs with step_trace_file)")
    ap.add_argument("--into", required=True, help='results file that gets the key "' + KEY + '"')
    ap.add_argument("--print-only", action="store_true", help="print the analysis, do not touch --into")
    args = ap.parse_args(argv)

    rerun = json.loads(Path(args.rerun).read_text(encoding="utf-8"))
    runs: Record = {}
    for run_id, entry in rerun["runs"].items():
        trace_file = entry.get("step_trace_file")
        if not trace_file:
            raise SystemExit(f"{run_id}: the rerun has no step_trace_file (run with --sim-step-trace)")
        meta, cols = read_trace(REPO / trace_file)
        res = analyse(meta, cols)
        sim_summary = ((entry["run_result"].get("simulators") or {}).get("s4") or {}).get("summary") or {}
        runner_flags = entry.get("vm_stalls_over_100_ms") or []
        res["this_run"] = {
            "rerun_of": run_id, "options": entry["options"], "flightctl_command": entry["flightctl_command"],
            "started_utc": entry["started_utc"], "ended_utc": entry["ended_utc"],
            "step_4": entry["step_4"], "step_4_failed_checks": entry["step_4_failed_checks"],
            "step_5": entry["step_5"], "pidin_lines": entry["pidin_lines"],
            "low_prio_percent": (entry.get("features") or {}).get("low_prio_percent"),
            "runner_missed_frames": entry["missed_frames"],
            "simulator_summary_missed_frames": sim_summary.get("missed_frames"),
            "simulator_summary_steps": sim_summary.get("steps"),
            "max_stale_ms_reported_by_the_simulator": sim_summary.get("max_stale_ms"),
            "trace_matches_the_runner": (res.get("missed_frames") or {}).get("missed") == sim_summary.get("missed_frames")
            and res.get("steps_after_arming") == (entry["missed_frames"] or {}).get("steps_after_arming"),
            "vm_stalls_over_100_ms_flagged_by_the_runner": runner_flags,
            "step_trace_file": trace_file,
        }
        runs[run_id] = res
    doc: Record = {
        "what": "what step 4's missed_frames are, from a per-step trace of the host simulator in a rerun of the P2 and "
                "P4 configurations (not the boots that are in 'runs')",
        "label": rerun.get("label"),
        "tool": "apps/flightctl/test/analyze_missed_frames.py; trace from host/sim/sim_bridge.py --step-trace",
        "clocks": "host: the simulator's perf_counter; simulated time: 1 ms per host step; guest: QNX CLOCK_MONOTONIC "
                  "stamped in the command; they are never mixed in one number",
        "timing_note": "QEMU/KVM nested in WSL2; one boot per run; comparisons only",
        "code": rerun.get("code"),
        "image_sha256": rerun.get("image_sha256"),
        "versions": {"qemu": rerun.get("qemu_version"), "sdp": rerun.get("sdp_version"),
                     "mujoco": rerun.get("mujoco_version"), "guest": rerun.get("guest_uname")},
        "runs": runs,
    }
    text = compact(json.dumps(doc, indent=2))
    if args.print_only:
        print(text)
        return 0
    path = Path(args.into)
    target = json.loads(path.read_text(encoding="utf-8"))
    if KEY in target:
        raise SystemExit(f'{path} already has "{KEY}"; it is not overwritten')
    target[KEY] = json.loads(text)
    path.write_text(json.dumps(target, indent=2) + "\n", encoding="utf-8")
    print(f'added "{KEY}" to {path}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
