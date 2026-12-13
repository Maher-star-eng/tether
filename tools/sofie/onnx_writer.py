"""Write a small multi-layer perceptron as an ONNX file, with no onnx or protobuf package.

Only what SOFIE's parser needs for Gemm/Relu/Sigmoid chains. Weights are stored as PyTorch stores them
(out_features x in_features, Gemm transB=1). Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"""
from __future__ import annotations

import struct

FLOAT = 1
ATTR_INT = 2


def _varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field(num: int, wire: int) -> bytes:
    return _varint(num << 3 | wire)


def _int(num: int, v: int) -> bytes:
    return _field(num, 0) + _varint(v)


def _bytes(num: int, data: bytes | str) -> bytes:
    if isinstance(data, str):
        data = data.encode()
    return _field(num, 2) + _varint(len(data)) + data


def tensor(name: str, dims: list[int], values: list[float]) -> bytes:
    return (b"".join(_int(1, d) for d in dims) + _int(2, FLOAT) + _bytes(8, name)
            + _bytes(9, struct.pack(f"<{len(values)}f", *values)))


def value_info(name: str, shape: list[int]) -> bytes:
    dims = b"".join(_bytes(1, _int(1, d)) for d in shape)
    tensor_type = _int(1, FLOAT) + _bytes(2, dims)
    return _bytes(1, name) + _bytes(2, _bytes(1, tensor_type))


def node(op: str, inputs: list[str], output: str, name: str, ints: dict[str, int] | None = None) -> bytes:
    attrs = b"".join(_bytes(5, _bytes(1, k) + _int(3, v) + _int(20, ATTR_INT)) for k, v in (ints or {}).items())
    return (b"".join(_bytes(1, i) for i in inputs) + _bytes(2, output) + _bytes(3, name) + _bytes(4, op) + attrs)


def mlp(layers: list[tuple[list[list[float]], list[float]]], name: str = "mlp") -> bytes:
    """layers = [(weight[out][in], bias[out]), ...]; ReLU between layers, Sigmoid at the end. Input shape [1, in]."""
    n_in = len(layers[0][0][0])
    nodes, inits, cur = [], [], "x"
    for i, (w, b) in enumerate(layers):
        out_n, in_n = len(w), len(w[0])
        inits.append(tensor(f"w{i}", [out_n, in_n], [v for row in w for v in row]))
        inits.append(tensor(f"b{i}", [out_n], list(b)))
        nodes.append(node("Gemm", [cur, f"w{i}", f"b{i}"], f"g{i}", f"gemm{i}", {"transB": 1}))
        last = i == len(layers) - 1
        nodes.append(node("Sigmoid" if last else "Relu", [f"g{i}"], "y" if last else f"r{i}",
                          f"sigmoid{i}" if last else f"relu{i}"))
        cur = f"r{i}"
    graph = (b"".join(_bytes(1, n) for n in nodes) + _bytes(2, name) + b"".join(_bytes(5, t) for t in inits)
             + _bytes(11, value_info("x", [1, n_in])) + _bytes(12, value_info("y", [1, len(layers[-1][0])])))
    return _int(1, 8) + _bytes(8, _bytes(1, "") + _int(2, 13)) + _bytes(7, graph)
