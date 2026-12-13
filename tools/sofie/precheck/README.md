# SOFIE pre-check (CLAUDE.md §8)

Does a SOFIE header for a dummy 8→16→1 MLP (`Options::kNoWeightFile`) build for x86_64 QNX 8.0 with `qcc`, against our own `sgemm_`, without `SOFIE_common.hxx`? **Yes (2026-12-13).**

```sh
source ~/qnx800/qnxsdp-env.sh
tools/sofie/precheck/precheck.sh <ROOT source checkout> <output directory outside the repo>
```

- ROOT is not built. SOFIE is plain C++, so `../build_sofie.sh` compiles its two source folders (`tmva/sofie`, `tmva/sofie_parsers`) from a ROOT source checkout, with a one-line stand-in for `Rtypes.h` and `-DR__BYTESWAP` (ROOT's configuration defines it on little-endian hosts; without it the parser byte-swaps the weights).
- ROOT source used: master at `d9f1c1a1`.
- The dummy ONNX file is written by `../onnx_writer.py` (no `onnx` package).
- Besides the compile, the header is run on the host against a numpy forward pass of the same weights (100 inputs, largest difference 1.8e-7).
- No ROOT, SOFIE or SDP file is committed.
