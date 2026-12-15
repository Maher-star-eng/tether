#!/usr/bin/env bash
# Run every host-side test. Needs a host C compiler and Python >= 3.10; no QNX, no QEMU.
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CC="${CC:-$(command -v cc || command -v gcc || true)}"
VENV_PY=""
for v in "$REPO/.venv/bin/python" "$REPO/.venv/Scripts/python.exe"; do
    [ -x "$v" ] && { VENV_PY="$v"; break; }
done
PY="${PYTHON:-${VENV_PY:-$(command -v python3 || command -v python || true)}}"
OUT="$REPO/build/host-tests"

[ -n "$CC" ] || { echo "test-host: no C compiler (set CC)" >&2; exit 1; }
[ -n "$PY" ] || { echo "test-host: no Python (set PYTHON)" >&2; exit 1; }
mkdir -p "$OUT"
export CC

# Every run keeps its full, unfiltered output (TEST-01).
LOGDIR="$REPO/logs/test-host"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$(date -u +%Y%m%dT%H%M%SZ).log"
exec > >(tee "$LOG") 2>&1
echo "test-host: full log in $LOG"
echo "test-host: python $("$PY" --version 2>&1) at $PY; git $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)"

echo "== C: wdt-i6300esb register sequences (fake device)"
W="$REPO/drivers/wdt-i6300esb"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$W" -I"$W/test" \
    -o "$OUT/test_esb_hw" "$W/test/test_esb_hw.c" "$W/test/fake_esb.c" "$W/esb_hw.c"
"$OUT/test_esb_hw"

echo "== C: wdt-i6300esb driver core (fake device)"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$W" -I"$W/test" -I"$REPO/include" \
    -o "$OUT/test_wdt_core" "$W/test/test_wdt_core.c" "$W/wdt_core.c" "$W/test/fake_esb.c" "$W/esb_hw.c"
"$OUT/test_wdt_core"

echo "== C: devp-ivshmem bridge core (fake shm)"
B="$REPO/drivers/devp-ivshmem"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$B" -I"$REPO/include" \
    -o "$OUT/test_bridge_core" "$B/test/test_bridge_core.c" "$B/bridge_core.c"
"$OUT/test_bridge_core"

echo "== C: devp-ivshmem ktrace core (BlackBox sealer & classifier)"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$B" -I"$REPO/include" \
    -o "$OUT/test_ktrace_core" "$B/test/test_ktrace_core.c" "$B/ktrace_core.c"
"$OUT/test_ktrace_core"

echo "== C: flightctl core"
F="$REPO/apps/flightctl"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$F" -I"$REPO/include" \
    -o "$OUT/test_flightctl_core" "$F/test/test_flightctl_core.c" "$F/flightctl_core.c" "$F/hover_ctl.c" -lm
"$OUT/test_flightctl_core"

echo "== C: seu-inject load ramp"
S="$REPO/apps/seu-inject"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$S" -o "$OUT/test_seu_ramp" "$S/test/test_seu_ramp.c"
"$OUT/test_seu_ramp"

echo "== C: kicker core"
K="$REPO/apps/kicker"
"$CC" -std=c11 -O2 -Wall -Wextra -Werror -Wconversion -I"$K" -I"$REPO/include" \
    -o "$OUT/test_kicker_core" "$K/test/test_kicker_core.c" "$K/kicker_core.c"
"$OUT/test_kicker_core"

# host/sim, tools/ftti, and tools/video (renderer/e2e) use mujoco when installed; tests skip cleanly without it.
for d in host/qmp host/bridge host/dashboard tools/killtest host/sim tools/ftti tools/video tools/demo tools/campaign tools/flight30 tools/latency tools/blackbox tools/linkguard; do
    echo "== Python: $d"
    (cd "$REPO/$d" && "$PY" -m unittest discover -v -s . -p "test_*.py")
done
echo "== all host tests passed"
