# Deadline-miss predictor (advisory only)

Optional MLP over the 10 ms `FEATURES` windows of `flightctl -F`, exported to a standalone C++ header with ROOT's SOFIE (`Options::kNoWeightFile`, no `SOFIE_common.hxx`). Rules were fixed before the data in `docs/decisions.md` (`SOFIE-03` and `SOFIE-04`). It is advisory only: its output goes to `FEATURES` and the dashboard chip, and it never changes control, heartbeats or kicks.

| File | Does |
|---|---|
| `dataset.py` | campaign event log → labelled 12-feature (`SOFIE-03`) or 24-feature slope (`SOFIE-04`) windows |
| `train.py TRAIN.jsonl OUT_DIR` | `SOFIE-03` 12→16→1 numpy training → `model.json`, `predictor.onnx` |
| `evaluate.py TEST.jsonl MODEL_DIR OUT.json` | `SOFIE-03` held-out scoring against a `cpu_permille` threshold |
| `sofie04.py train\|eval ...` | `SOFIE-04` 24→16→1 training and held-out scoring against `cpu_permille` and 5-window CPU-slope baselines |
| `build_header.sh ROOT_SRC SOFIE_BUILD_DIR [MODEL.json]` | model JSON (`model-sofie04.json` by default) → SOFIE header (`kNoWeightFile`) in `apps/flightctl/gen/` |

```sh
python3 -m unittest discover -s tools/sofie/predictor -p "test_*.py"   # needs numpy (12 tests)
tools/sofie/predictor/build_header.sh <ROOT source checkout> <build dir outside the repo>
make -C apps/flightctl ai                                              # QNX environment sourced
```

- `model.json` (`SOFIE-03`, untouched): 12→16→1 trained on 400 step faults (seed 7, `results/campaign-400.json`), evaluated on 100 held-out faults (seed 11, `results/campaign-100.json`, `results/sofie-predictor.json`).
- `model-sofie04.json` (`SOFIE-04`, default in `flightctl-ai`): 24→16→1 (12 window features + 5-window slopes) trained on 400 step + gradual faults (seed 13, `results/campaign-mix-400-13.json`), evaluated on 200 held-out faults (seed 17, `results/campaign-mix-200-17.json`, `results/sofie-predictor-04.json`). Under the fixed `SOFIE-04` rule (`mlp_better_than_both_baselines: false`), it is not called better than both simple baselines.
