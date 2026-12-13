# Deadline-miss predictor (advisory only)

A 12→16→1 MLP over the 10 ms `FEATURES` windows of `flightctl -F`. Rules, fixed before the data: `docs/decisions.md` SOFIE-03. It never changes control, heartbeats or kicks.

| File | Does |
|---|---|
| `dataset.py` | campaign event log → labelled windows |
| `train.py TRAIN.jsonl OUT_DIR` | numpy training → `model.json`, `predictor.onnx` |
| `evaluate.py TEST.jsonl MODEL_DIR OUT.json` | AUC, precision, recall, lead time, against a CPU threshold |
| `build_header.sh ROOT_SRC SOFIE_BUILD_DIR` | `model.json` → SOFIE header (`kNoWeightFile`) in `apps/flightctl/gen/` |

```sh
python3 -m unittest discover -s tools/sofie/predictor -p "test_*.py"   # needs numpy
tools/sofie/predictor/build_header.sh <ROOT source checkout> <build dir outside the repo>
make -C apps/flightctl ai                                              # QNX environment sourced
```

`model.json` is the model trained on the 400-fault campaign (seed 7, `results/campaign-400.json`).
