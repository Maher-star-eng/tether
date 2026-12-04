#!/usr/bin/env bash
# Run one Python test directory N times to catch a rare failure. Every run's full,
# unfiltered output is saved; nothing is grepped away.
#   scripts/loop-tests.sh [-n N] [-k] [-t TEST] DIR   e.g. scripts/loop-tests.sh -n 50 host/sim
#   -k       keep going after the first failure (default: stop at the first failure)
#   -t TEST  run only this unittest id inside DIR (e.g. test_sim_bridge.SimBridgeTests.test_12_smoke_dashboard_subprocess)
# Logs: logs/loop/<dir>-<UTC time>/run-NNN.log, plus summary.txt in the same folder.
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
set -uo pipefail

N=50
KEEP=0
ONLY=""
while getopts "n:kt:" opt; do
    case "$opt" in
        n) N="$OPTARG" ;;
        k) KEEP=1 ;;
        t) ONLY="$OPTARG" ;;
        *) echo "usage: $0 [-n N] [-k] [-t TEST] DIR" >&2; exit 2 ;;
    esac
done
shift $((OPTIND - 1))
[ $# -eq 1 ] || { echo "usage: $0 [-n N] [-k] [-t TEST] DIR" >&2; exit 2; }

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PY=""
for v in "$REPO/.venv/bin/python" "$REPO/.venv/Scripts/python.exe"; do
    [ -x "$v" ] && { VENV_PY="$v"; break; }
done
PY="${PYTHON:-${VENV_PY:-$(command -v python3 || command -v python || true)}}"
[ -n "$PY" ] || { echo "loop-tests: no Python (set PYTHON)" >&2; exit 1; }
DIR="$1"
[ -d "$REPO/$DIR" ] || { echo "loop-tests: no directory $DIR" >&2; exit 1; }

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
TAG="$(echo "$DIR" | tr '/' '_')"
[ -z "$ONLY" ] || TAG="$TAG-$(echo "$ONLY" | sed 's/.*\.//')"
LOGDIR="$REPO/logs/loop/$TAG-$STAMP"
mkdir -p "$LOGDIR"
SUMMARY="$LOGDIR/summary.txt"
{
    echo "dir: $DIR"
    echo "test: ${ONLY:-all (discover)}"
    echo "runs requested: $N"
    echo "python: $("$PY" --version 2>&1)"
    echo "git: $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    echo "started (UTC): $STAMP"
} > "$SUMMARY"

pass=0
fail=0
for i in $(seq 1 "$N"); do
    log="$LOGDIR/run-$(printf '%03d' "$i").log"
    t0=$(date +%s)
    if [ -n "$ONLY" ]; then
        (cd "$REPO/$DIR" && "$PY" -m unittest -v "$ONLY") > "$log" 2>&1
    else
        (cd "$REPO/$DIR" && "$PY" -m unittest discover -v -s . -p "test_*.py") > "$log" 2>&1
    fi
    rc=$?
    t1=$(date +%s)
    if [ "$rc" -eq 0 ]; then
        pass=$((pass + 1))
        echo "run $i: PASS ($((t1 - t0)) s)" | tee -a "$SUMMARY"
    else
        fail=$((fail + 1))
        echo "run $i: FAIL rc=$rc ($((t1 - t0)) s) log=$log" | tee -a "$SUMMARY"
        # Name the failing tests in the summary; the full log stays untouched next to it.
        grep -E '^(FAIL|ERROR):' "$log" | sed 's/^/    /' | tee -a "$SUMMARY"
        [ "$KEEP" -eq 1 ] || break
    fi
done
echo "result: $pass passed, $fail failed, of $((pass + fail)) runs" | tee -a "$SUMMARY"
echo "logs: $LOGDIR"
[ "$fail" -eq 0 ]
