#!/usr/bin/env bash
# Generate the flightctl-ai model header from model-sofie04.json (or a given model JSON) with SOFIE (kNoWeightFile), into apps/flightctl/gen/.
# Usage: build_header.sh ROOT_SRC SOFIE_BUILD_DIR [MODEL_JSON]   then: make -C apps/flightctl ai
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root_src="${1:?usage: build_header.sh ROOT_SRC SOFIE_BUILD_DIR [MODEL_JSON]}"
out="${2:?usage: build_header.sh ROOT_SRC SOFIE_BUILD_DIR [MODEL_JSON]}"
model_json="${3:-$here/model-sofie04.json}"
gen="$here/../../../apps/flightctl/gen"
python="${PYTHON:-python3}"
[ -x "$out/gen_header" ] || bash "$here/../build_sofie.sh" "$root_src" "$out"
mkdir -p "$gen"
PYTHONPATH="$here/.." "$python" -B - "$model_json" "$out/predictor.onnx" "$gen/predictor_config.h" <<'PY'
import json, sys
import onnx_writer
model = json.load(open(sys.argv[1], encoding="utf-8"))
open(sys.argv[2], "wb").write(onnx_writer.mlp([(l["w"], l["b"]) for l in model["layers"]], "predictor"))
open(sys.argv[3], "w", encoding="utf-8").write(
    "/* generated from model.json by build_header.sh */\n"
    f"#define PREDICTOR_THRESHOLD {model['threshold']:.9e}f\n")
PY
"$out/gen_header" "$out/predictor.onnx" "$gen/predictor_model.hxx"
[ "$(grep -c SOFIE_common.hxx "$gen/predictor_model.hxx" || true)" = 0 ]
echo "build_header: $gen"
