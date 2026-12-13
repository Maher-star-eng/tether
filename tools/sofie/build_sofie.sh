#!/usr/bin/env bash
# Build SOFIE's code generator from a ROOT source checkout, without building ROOT (SOFIE is plain C++).
# Usage: tools/sofie/build_sofie.sh ROOT_SRC OUT_DIR     (OUT_DIR outside the repository)
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root_src="${1:?usage: build_sofie.sh ROOT_SRC OUT_DIR}"
out="${2:?usage: build_sofie.sh ROOT_SRC OUT_DIR}"
s="$root_src/tmva/sofie"
p="$root_src/tmva/sofie_parsers"
[ -f "$s/src/RModel.cxx" ] || { echo "build_sofie: no SOFIE sources under $root_src" >&2; exit 1; }
mkdir -p "$out/obj"
# R__BYTESWAP is what ROOT's configuration defines on little-endian hosts; without it the parser swaps the weights.
# The stub comes first so its Rtypes.h wins over ROOT's; the two core headers SOFIE includes are header-only.
flags=(-std=c++20 -O1 -DR__BYTESWAP -I"$here/stub" -I"$s/inc" -I"$p/inc" -I"$p/src"
       -I"$root_src/core/foundation/inc" -I"$root_src/core/base/inc")
ls "$s"/src/*.cxx "$p"/src/*.cxx | xargs -P "$(nproc)" -I{} sh -c \
    'o="$1/obj/$(basename "$2" .cxx).o"; shift 2; exec g++ "$@" -o "$o"' sh "$out" {} "${flags[@]}" -c {}
g++ "${flags[@]}" -o "$out/gen_header" "$here/gen_header.cpp" "$out"/obj/*.o
echo "build_sofie: $out/gen_header"
