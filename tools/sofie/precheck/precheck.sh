#!/usr/bin/env bash
# The SOFIE pre-check (CLAUDE.md §8): generate a header for a dummy 8->16->1 MLP with kNoWeightFile,
# check SOFIE_common.hxx is absent, run it on the host against numpy, compile it with qcc for x86_64 QNX
# against our own column-major sgemm_. Usage: precheck.sh ROOT_SRC OUT_DIR  (QNX environment sourced)
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root_src="${1:?usage: precheck.sh ROOT_SRC OUT_DIR}"
out="${2:?usage: precheck.sh ROOT_SRC OUT_DIR}"
python="${PYTHON:-python3}"
bash "$here/../build_sofie.sh" "$root_src" "$out"
"$python" "$here/dummy_model.py" "$out/dummy.onnx"
"$out/gen_header" "$out/dummy.onnx" "$out/dummy.hxx"
n=$(grep -c 'SOFIE_common.hxx' "$out/dummy.hxx" || true)
echo "precheck: SOFIE_common.hxx occurrences: $n"
[ "$n" = 0 ]
defs=(-DMODEL_HEADER='"dummy.hxx"' -DMODEL_NS=TMVA_SOFIE_dummy)
gcc -O2 -c "$here/sgemm.c" -o "$out/sgemm_host.o"
g++ -std=c++17 -O2 "${defs[@]}" -I"$out" "$here/main.cpp" "$out/sgemm_host.o" -o "$out/host_check"
PYTHONPATH="$here" "$python" -B "$here/check_outputs.py" 1 "$out/host_check"
echo "precheck: qcc $(qcc -V 2>&1 | grep -m1 -o 'gcc_ntox86_64[^ ]*' || true)"
set -x
qcc -Vgcc_ntox86_64 -O2 -Wall -c "$here/sgemm.c" -o "$out/sgemm_qnx.o"
q++ -Vgcc_ntox86_64 -std=gnu++17 -O2 -Wall "${defs[@]}" -I"$out" "$here/main.cpp" "$out/sgemm_qnx.o" -o "$out/dummy_qnx"
set +x
ls -l "$out/dummy_qnx" | awk '{print "precheck: built", $5, "bytes"}'
file "$out/dummy_qnx" | sed 's#^.*/##'
echo "precheck: PASS"
