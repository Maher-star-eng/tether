#!/usr/bin/env python3
"""Run the two driver QEMU suites many times, unattended (docs/decisions.md EVID-01).

Rules, fixed before the first counted run:
- The suites are tools/wdtctl/run_wdt_qemu.py and tools/tetherctl/run_devp_qemu.py, unchanged. A run passes
  only if the suite itself says so: its JSON has "pass": true and it exits 0.
- Runs alternate (wdt 01, devp 01, wdt 02, ...), one QEMU at a time, so both suites see the same host period.
- Each run boots a fresh copy of one built image (ifs.bin and the disk), with its own shared-memory file and
  QMP socket, so no run inherits another run's disk or files.
- No run is ever repeated. A run that was started and left no result JSON counts as failed.
- A run longer than --run-timeout is interrupted and counts as failed.
- A failure does not stop the loop. It stops early only if QEMU does not start (the serial transcript has
  neither "SeaBIOS" nor "Startup complete"), or if two runs in a row leave no result JSON.

Per run: results/runs/<suite>/run-NN.json is the suite's own JSON; logs/runs/<suite>/run-NN/ (git-ignored)
holds the complete suite output, serial transcript and QMP log. Nothing is filtered; only the repository path,
the home path and the user name are replaced by <repo>, ~ and <user>. results/<suite>-qemu-x<N>.json is the
summary, rewritten after every run. Starting the script again continues where it stopped.

Clocks (CLOCK-01): every number in a summary names its clock, "guest" or "host"; none mixes the two.

Usage, in the WSL clone after the drivers, tools and image are built:
  python3 tools/campaign/repeat_qemu_suites.py --runs 20
  python3 tools/campaign/repeat_qemu_suites.py --runs 20 --summarise-only

The summaries' "notes" (host sleeps, clock agreement, longest stalls) were added after the first counted batch
had started; they are observations and change no pass or loop rule above. If logs/runs/windows-standby.json
exists (a list of {"entered_utc", "left_utc", "reason"}), the notes also name the runs each period overlaps.

Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import pwd
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
LABEL = "QEMU/KVM nested in WSL2 (Ubuntu 24.04 on Windows 11 Hyper-V)"
SLEEP_NOTE_S = 10.0  # wall clock ahead of the monotonic clock by more than this: the host slept (a note only)
IMAGE_FILES = ("ifs.bin", "disk-qemu", "disk-qemu.vmdk")  # what scripts/qemu-base.args boots from output/
SUITES: dict[str, dict[str, Any]] = {
    "wdt": {"script": "tools/wdtctl/run_wdt_qemu.py", "optional_steps": ("11",),
            "serial": "wdt-qemu-serial.txt", "qmp_log": "wdt-qemu-qmp.jsonl",
            "binaries": ("drivers/wdt-i6300esb/wdt-i6300esb", "tools/wdtctl/wdtctl")},
    "devp": {"script": "tools/tetherctl/run_devp_qemu.py", "optional_steps": (),
             "serial": "devp-qemu-serial.txt", "qmp_log": "devp-qemu-qmp.jsonl",
             "binaries": ("drivers/devp-ivshmem/devp-ivshmem", "tools/tetherctl/tetherctl")},
}

# name -> (clock, path). wdt paths start at the run JSON; devp echo paths start at one echo run of step 4.
WDT_METRICS = {
    "kick_hold_kicks": ("count", ("steps", "5", "kicks")),
    "kick_hold_run_s": ("host", ("steps", "5", "host_seconds_for_the_run")),
    "bite_after_enable_ms": ("host", ("timing", "step7_bite", "enable_line_to_qmp_watchdog_ms")),
    "bite_after_driver_kill_ms": ("host", ("timing", "step10_bite_after_slay", "enable_line_to_qmp_watchdog_ms")),
    "qmp_watchdog_to_reset_ms_step7": ("host", ("timing", "step7_bite", "qmp_watchdog_to_qmp_reset_ms")),
    "reset_to_startup_complete_s_step7": ("host", ("timing", "step7_bite", "qmp_reset_to_guest_startup_complete_s")),
    "last_waiting_line_ms_step7": ("guest", ("steps", "7", "last_waiting_elapsed_ms_guest")),
}
DEVP_ECHO_METRICS = {
    "answer_gap_p99_ns_le": ("guest", ("metrics", "answer_gap_p99_ns_le")),
    "answer_gap_max_ns": ("guest", ("metrics", "answer_gap_max_ns")),
    "driver_tick_late_max_ns": ("guest", ("metrics", "driver_stats", "tick_late_max_ns")),
    "driver_interarrival_max_ns": ("guest", ("metrics", "driver_stats", "interarrival_max_ns")),
    "echo_ns_p99": ("host", ("metrics", "echo_ns_p99")),
    "echo_ns_max": ("host", ("metrics", "echo_ns_max")),
    "missed_share_written_minus_echoed": ("host", ("metrics", "host_missed_share_written_minus_echoed")),
    "skipped_share_seen_by_guest": ("guest", ("metrics", "guest_skipped_share")),
    "answers_per_s": ("host", ("metrics", "answers_per_s_host")),
    "publisher_late_max_ns": ("host", ("host_summary", "host_late_ns_max")),
}
DEVP_OTHER_METRICS = {
    "restart_downtime_ns": ("host", ("steps", "5", "host_downtime_ns")),
    "restart_answer_gap_max_ns": ("guest", ("steps", "5", "echo_line", "answer_gap_max_ns")),
    "wait_200ms_timeout_after_ms": ("guest", ("steps", "2", "timeout_after_ms_guest")),
    "driver_death_error_after_ms": ("guest", ("steps", "10", "error_after_ms_guest")),
}
DEVP_ECHO_BLOCKS = {"echo_fifo50": ("steps", "4", "gate_run_fifo50"),
                    "echo_default_priority": ("steps", "4", "recorded_run_default_priority")}


def utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dig(data: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def metrics_of(suite: str, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """One run's numbers, grouped; a number the run did not produce is None."""
    if suite == "wdt":
        return {"wdt": {name: dig(data, path) for name, (_, path) in WDT_METRICS.items()}}
    groups = {group: {name: dig(dig(data, base), path) for name, (_, path) in DEVP_ECHO_METRICS.items()}
              for group, base in DEVP_ECHO_BLOCKS.items()}
    groups["other"] = {name: dig(data, path) for name, (_, path) in DEVP_OTHER_METRICS.items()}
    return groups


def clocks_of(suite: str) -> dict[str, dict[str, str]]:
    if suite == "wdt":
        return {"wdt": {n: c for n, (c, _) in WDT_METRICS.items()}}
    echo = {n: c for n, (c, _) in DEVP_ECHO_METRICS.items()}
    out = {group: echo for group in DEVP_ECHO_BLOCKS}
    out["other"] = {n: c for n, (c, _) in DEVP_OTHER_METRICS.items()}
    return out


def over_runs(suite: str, runs: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for group, names in clocks_of(suite).items():
        result[group] = {}
        for name, clock in names.items():
            values = [(r["metrics"][group][name], r["run"]) for r in runs
                      if r.get("metrics") and r["metrics"][group][name] is not None]
            if not values:
                result[group][name] = {"clock": clock, "runs_with_value": 0}
                continue
            low, high = min(values), max(values)
            result[group][name] = {"clock": clock, "min": low[0], "run_of_min": low[1], "max": high[0],
                                   "run_of_max": high[1], "runs_with_value": len(values)}
    return result


def epoch(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def sleep_notes(records: list[dict[str, Any]], standby: list[dict[str, str]]) -> dict[str, Any]:
    slept = [r for r in records if (r.get("wall_minus_monotonic_s") or 0) > SLEEP_NOTE_S]
    notes: dict[str, Any] = {"host_sleeps": {
        "meaning": f"runs whose wall-clock time exceeded the host monotonic time by more than {SLEEP_NOTE_S} s: "
                   "the PC slept during the run, and the monotonic clock did not count (all of) the sleep",
        "runs": [{"run": r["run"], "result": r["result"], "wall_minus_monotonic_s": r["wall_minus_monotonic_s"],
                  "run_host_monotonic_s": r.get("host_seconds"), "started_utc": r.get("started_utc")} for r in slept]}}
    asleep = {r["run"] for r in slept}
    if standby:
        hits = []
        for period in standby:
            begin, end = epoch(period["entered_utc"]), epoch(period["left_utc"])
            for r in records:
                start = epoch(r["started_utc"])
                stop = start + (r.get("host_seconds") or 0) + (r.get("wall_minus_monotonic_s") or 0)
                if begin < stop and end > start:
                    hits.append({"run": r["run"], "result": r["result"], "seconds": round(end - begin), **period})
                    asleep.add(r["run"])
        notes["host_sleeps"]["windows_standby_periods"] = {
            "source": "Windows System log (Kernel-Power 506/507 and 42/107), read after the batch; UTC. 'seconds' is "
                      "the whole standby period; the VM does not freeze for all of it (a run can even start inside "
                      "one), so compare with the run's wall_minus_monotonic_s",
            "overlapping_runs": hits}
    notes["wall_vs_monotonic_clock"] = {
        "meaning": "runs without a sleep: how much WSL's wall clock gained on its monotonic clock, in percent of "
                   "the run. 'host' durations here use the monotonic (or perf_counter) clock. Which of the two "
                   "clocks is off was not determined",
        "percent_by_run": {str(r["run"]): round(100.0 * r["wall_minus_monotonic_s"] / r["host_seconds"], 1)
                           for r in records
                           if r["run"] not in asleep and r.get("host_seconds") and "wall_minus_monotonic_s" in r}}
    return notes


def notes_of(suite: str, records: list[dict[str, Any]], standby: list[dict[str, str]]) -> dict[str, Any]:
    """Observations written next to the results. They decide nothing: no pass or loop rule reads them."""
    notes = sleep_notes(records, standby)
    if suite != "devp":
        return notes
    echo_runs = []
    for r in records:
        for group in DEVP_ECHO_BLOCKS:
            m = (r.get("metrics") or {}).get(group, {})
            if m.get("answer_gap_max_ns") is not None:
                echo_runs.append({"run": r["run"], "echo_run": group,
                                  "answer_gap_max_ns_guest": m["answer_gap_max_ns"],
                                  "echo_ns_max_host": m.get("echo_ns_max"),
                                  "publisher_late_max_ns_host": m.get("publisher_late_max_ns"),
                                  "driver_tick_late_max_ns_guest": m.get("driver_tick_late_max_ns"),
                                  "driver_interarrival_max_ns_guest": m.get("driver_interarrival_max_ns")})
    names = ("answer_gap_max_ns_guest", "echo_ns_max_host")

    def worst(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
        have = [e for e in items if e[name] is not None]
        if not have:
            return None
        top = max(have, key=lambda e: e[name])
        return {"value": top[name], "run": top["run"], "echo_run": top["echo_run"]}

    notes["pauses"] = {
        "meaning": "longest stalls of the two echo runs of step 4 (the deliberate host restart of step 5 is not "
                   "counted). Guest and host numbers are separate maxima on separate clocks, never subtracted. "
                   "publisher_late is the host publisher's own worst wake-up lateness in that echo run; "
                   "driver_tick_late is the guest driver's own worst lateness of its 1 ms tick",
        "max_over_all_runs": {n: worst(echo_runs, n) for n in names},
        "per_run_max": [{"run": r["run"], **{n: (worst([e for e in echo_runs if e["run"] == r["run"]], n) or {})
                                             .get("value") for n in names}} for r in records],
        "five_largest_by_answer_gap": sorted(echo_runs, key=lambda e: -e["answer_gap_max_ns_guest"])[:5]}
    return notes


def failure_of(suite: str, data: dict[str, Any] | None, exit_code: int | None, timed_out: bool) -> dict[str, Any]:
    why: dict[str, Any] = {"exit_code": exit_code, "timed_out": timed_out}
    if data is None:
        why["cause"] = "no result JSON written"
        return why
    steps = data.get("steps", {})
    why["failing_steps"] = [f"{n} {s['title']}" for n, s in steps.items() if s.get("result") == "fail"]
    why["failed_checks"] = {n: [k for k, ok in s.get("checks", {}).items() if not ok]
                            for n, s in steps.items() if s.get("result") == "fail"}
    why["steps_not_run"] = [f"{n} {s['title']}" for n, s in steps.items() if s.get("result") == "not run"]
    why["aborted"] = data.get("aborted")
    if not dig(data, ("qmp_watcher", "connected")):
        why["qmp_watcher"] = data.get("qmp_watcher")
    if suite == "devp":
        why["unexpected_qmp_events"] = [e["event"] for e in data.get("qmp_events", [])
                                        if e["event"] in ("RESET", "WATCHDOG", "GUEST_PANICKED")]
    return why


def pids_with(needles: tuple[str, ...]) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if any(n in cmd for n in needles):
                found.append(int(entry.name))
    return found


def qemu_count() -> int:
    count = 0
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                count += (entry / "comm").read_text().startswith("qemu-system")
            except OSError:
                pass
    return count


def scrub(path: Path) -> None:
    """Replace private strings in a log; every line is kept."""
    data = path.read_bytes()
    user = pwd.getpwuid(os.getuid()).pw_name
    pairs = [(str(REPO), "<repo>"), (str(Path.home()), "~")] + ([(user, "<user>")] if len(user) >= 3 else [])
    for private, public in pairs:
        data = data.replace(private.encode(), public.encode())
    path.write_bytes(data)


def scrub_logs(log_dir: Path) -> None:
    for log in sorted(log_dir.iterdir()):
        if log.is_file() and log.name not in ("started", "meta.json"):
            scrub(log)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git(*cmd: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *cmd], capture_output=True, text=True).stdout.strip()


def load_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class Batch:
    def __init__(self, args: argparse.Namespace) -> None:
        self.runs = args.runs
        self.run_timeout = args.run_timeout
        self.image = REPO / "build" / "image"
        self.fresh = REPO / "build" / "x20-image"
        self.results = REPO / "results"
        self.logs = REPO / "logs" / "runs"
        self.records: dict[str, list[dict[str, Any]]] = {s: [] for s in SUITES}
        self.stopped: str | None = None
        self.no_result_streak = 0
        self.child: subprocess.Popen[bytes] | None = None

    # ---- set-up ----
    def preflight(self) -> list[str]:
        problems = [f"missing image file output/{n}" for n in IMAGE_FILES if not (self.image / "output" / n).is_file()]
        for suite in SUITES.values():
            problems += [f"missing {p}" for p in (suite["script"], *suite["binaries"]) if not (REPO / p).is_file()]
        if qemu_count():
            problems.append("a QEMU process is already running")
        return problems

    def batch_info(self) -> dict[str, Any]:
        """Written once at the first start and kept over restarts; a rebuilt image stops the batch."""
        path = self.logs / "batch.json"
        image = {n: sha256(self.image / "output" / n) for n in IMAGE_FILES}
        info = load_json(path)
        if info is None:
            info = {"started_utc": utc(), "git_commit": git("rev-parse", "--short", "HEAD"),
                    "uncommitted_changes_in_sources": git("status", "--porcelain", "--", "drivers", "include",
                                                          "tools", "scripts", "host"),
                    "image_sha256": image, "runs_requested": self.runs, "run_timeout_s": self.run_timeout}
            save_json(path, info)
        elif info["image_sha256"] != image:
            raise SystemExit("the image changed since this batch started; use a clean results/runs and logs/runs")
        return info

    def fresh_image(self) -> None:
        shutil.rmtree(self.fresh, ignore_errors=True)
        (self.fresh / "output").mkdir(parents=True)
        for name in IMAGE_FILES:
            shutil.copyfile(self.image / "output" / name, self.fresh / "output" / name)
        if (self.image / "qemu-base.args").is_file():
            shutil.copyfile(self.image / "qemu-base.args", self.fresh / "qemu-base.args")

    # ---- one run ----
    def run_one(self, key: str, number: int) -> None:
        suite = SUITES[key]
        name = f"run-{number:02d}"
        log_dir = self.logs / key / name
        run_json = self.results / "runs" / key / f"{name}.json"
        meta_path, marker = log_dir / "meta.json", log_dir / "started"
        meta = load_json(meta_path)
        if meta is None and marker.exists():  # started before, and the loop died during it
            scrub_logs(log_dir)
            meta = self.judge(key, number, run_json, None, False,
                              {"started_utc": marker.read_text().strip(), "note": "the loop was interrupted"})
            save_json(meta_path, meta)
        if meta is not None:
            self.records[key].append(meta)
            return
        if run_json.exists():
            raise SystemExit(f"{run_json.relative_to(REPO)} exists without a record of its start; not overwriting it")

        shm, qmp = f"/dev/shm/tether-x20-{key}", f"/tmp/tether-qmp-x20-{key}.sock"
        self.fresh_image()
        log_dir.mkdir(parents=True, exist_ok=True)
        run_json.parent.mkdir(parents=True, exist_ok=True)
        started = utc()
        marker.write_text(started + "\n")
        info: dict[str, Any] = {"started_utc": started, "other_qemu_at_start": qemu_count(),
                                "load_1m_start": os.getloadavg()[0]}
        command = [sys.executable, str(REPO / suite["script"]), "--json", str(run_json), "--raw-dir", str(log_dir),
                   "--shm", shm, "--qmp", qmp]
        env = dict(os.environ, TETHER_IMAGE_DIR=str(self.fresh), PYTHONUNBUFFERED="1")
        wall, mono, timed_out = time.time(), time.monotonic(), False
        with (log_dir / "suite-output.txt").open("wb") as out:
            self.child = subprocess.Popen(command, cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                          stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = self.child.wait(timeout=self.run_timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                code = self.stop_child()
        self.child = None
        info["host_seconds"] = round(time.monotonic() - mono, 1)
        info["wall_minus_monotonic_s"] = round(time.time() - wall - (time.monotonic() - mono), 1)  # host asleep?
        info["load_1m_end"] = os.getloadavg()[0]
        strays = pids_with((shm, qmp))
        for pid in strays:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        info["stray_processes_killed"] = len(strays)
        scrub_logs(log_dir)
        meta = self.judge(key, number, run_json, code, timed_out, info)
        save_json(meta_path, meta)
        self.records[key].append(meta)

        serial = log_dir / suite["serial"]
        if serial.is_file():
            text = serial.read_bytes()
            if b"SeaBIOS" not in text and b"Startup complete" not in text:
                self.stopped = f"QEMU did not start in {key} {name} (no firmware or kernel output)"
        self.no_result_streak = self.no_result_streak + 1 if not run_json.exists() else 0
        if self.no_result_streak >= 2 and not self.stopped:
            self.stopped = f"two runs in a row left no result JSON (last: {key} {name})"

    def stop_child(self) -> int | None:
        assert self.child is not None
        self.child.send_signal(signal.SIGINT)  # lets the suite write its serial log and quit QEMU
        try:
            return self.child.wait(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(self.child.pid, signal.SIGKILL)
            return self.child.wait()

    def judge(self, key: str, number: int, run_json: Path, code: int | None, timed_out: bool,
              info: dict[str, Any]) -> dict[str, Any]:
        data = load_json(run_json)
        exit_ok = code == 0 or (code is None and "note" in info)  # interrupted loop: the JSON alone decides
        passed = data is not None and data.get("pass") is True and exit_ok and not timed_out
        meta: dict[str, Any] = {"run": number, "result": "pass" if passed else "fail", "exit_code": code,
                                "timed_out": timed_out, **info}
        if data is not None:
            meta["run_json"] = f"results/runs/{key}/run-{number:02d}.json"
            meta["metrics"] = metrics_of(key, data)
            meta["code"] = data.get("code")
            meta["versions"] = {"qemu": data.get("qemu_version"), "sdp": data.get("sdp_version"),
                                "guest_uname": data.get("guest_uname")}
            optional = [f"{n} {s['title']}" for n, s in data.get("steps", {}).items()
                        if n in SUITES[key]["optional_steps"] and s.get("result") != "pass"]
            if optional:
                meta["optional_steps_not_passed"] = optional
        if not passed:
            meta["failure"] = failure_of(key, data, code, timed_out)
            if "note" in info:
                meta["failure"]["note"] = info["note"]
        return meta

    # ---- summaries ----
    def summarise(self, info: dict[str, Any]) -> None:
        for key, records in self.records.items():
            if not records:
                continue
            seen = [r for r in records if r.get("versions")]
            codes = [r["code"] for r in records if r.get("code")]
            passed = sum(r["result"] == "pass" for r in records)
            summary = {
                "label": LABEL,
                "suite": SUITES[key]["script"],
                "rules": "module docstring of tools/campaign/repeat_qemu_suites.py; the suite's own docstring for "
                         "its steps and pass rules",
                "runs_requested": self.runs,
                "runs": len(records),
                "passed": passed,
                "failed": len(records) - passed,
                "result": f"{passed} of {len(records)}",
                "failed_runs": [{"run": r["run"], **r["failure"]} for r in records if r["result"] != "pass"],
                "stopped_early": self.stopped,
                "git_commit": info["git_commit"],
                "uncommitted_changes_in_sources": info["uncommitted_changes_in_sources"],
                "commits_in_run_jsons": sorted({c["commit"] for c in codes if c.get("commit")}),
                "qemu_version": sorted({r["versions"]["qemu"] for r in seen if r["versions"]["qemu"]}),
                "sdp_version": sorted({r["versions"]["sdp"] for r in seen if r["versions"]["sdp"]}),
                "guest_uname": sorted({r["versions"]["guest_uname"] for r in seen if r["versions"]["guest_uname"]}),
                "binaries_sha256": {k: sorted({c[k] for c in codes if k in c})
                                    for k in sorted({k for c in codes for k in c if k.startswith("sha256_")})},
                "image_sha256": info["image_sha256"],
                "batch_started_utc": info["started_utc"],
                "summary_written_utc": utc(),
                "host": {"kernel": platform.release(), "python": platform.python_version(), "cpus": os.cpu_count(),
                         "note": "load averages are WSL only; Windows-side load is not captured"},
                "clock_rule": "every number is on one clock, named in 'clocks' (CLOCK-01); guest timings are "
                              "comparisons only, the guest clock runs fast against the host",
                "clocks": clocks_of(key),
                "min_and_max_over_runs": over_runs(key, records),
                "notes": notes_of(key, records, load_json(self.logs / "windows-standby.json") or []),
                "summary_code_commit": git("log", "-1", "--format=%h", "--", "tools/campaign/repeat_qemu_suites.py"),
                "per_run": [{k: v for k, v in r.items() if k not in ("code", "versions", "failure")} for r in records],
            }
            save_json(self.results / f"{key}-qemu-x{self.runs}.json", summary)

    def summarise_only(self) -> int:
        """Rewrite the summaries from the per-run records of a batch; runs nothing and judges nothing again."""
        info = load_json(self.logs / "batch.json")
        if info is None:
            print("no batch to summarise (logs/runs/batch.json is missing)")
            return 2
        for key in SUITES:
            for number in range(1, self.runs + 1):
                meta = load_json(self.logs / key / f"run-{number:02d}" / "meta.json")
                if meta is not None:
                    self.records[key].append(meta)
            old = load_json(self.results / f"{key}-qemu-x{self.runs}.json")
            self.stopped = self.stopped or (old or {}).get("stopped_early")
            print(f"{key}: {sum(r['result'] == 'pass' for r in self.records[key])} of {len(self.records[key])} passed")
        self.summarise(info)
        return 0

    def go(self) -> int:
        problems = self.preflight()
        if problems:
            print("not started:", "; ".join(problems))
            return 2
        info = self.batch_info()
        for number in range(1, self.runs + 1):
            for key in SUITES:
                if self.stopped:
                    break
                self.run_one(key, number)
                last = self.records[key][-1]
                print(f"{utc()} {key:>4} {number:02d}/{self.runs} {last['result'].upper()}  "
                      f"{last.get('host_seconds', '-')} s", flush=True)
                self.summarise(info)
        self.summarise(info)
        shutil.rmtree(self.fresh, ignore_errors=True)
        for key, records in self.records.items():
            print(f"{key}: {sum(r['result'] == 'pass' for r in records)} of {len(records)} passed")
        print("stopped early:" if self.stopped else "done", self.stopped or "")
        return 0 if not self.stopped else 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--runs", type=int, default=20, help="runs of each suite")
    ap.add_argument("--run-timeout", type=float, default=900.0, help="seconds before a run is interrupted")
    ap.add_argument("--summarise-only", action="store_true", help="rewrite the summaries from the records; run nothing")
    args = ap.parse_args(argv)
    batch = Batch(args)
    if args.summarise_only:
        return batch.summarise_only()

    def on_term(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, on_term)
    try:
        return batch.go()
    except KeyboardInterrupt:
        if batch.child is not None and batch.child.poll() is None:
            batch.stop_child()
        print("interrupted; start again to continue (the interrupted run counts as failed)")
        return 130


if __name__ == "__main__":
    sys.exit(main())
