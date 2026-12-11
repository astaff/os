#!/usr/bin/env python3
"""
Export BN-folded FP16 weights + FP32 biases + activation flags for all 111 active
YOLO26n-pose Conv/DWConv ops into a compact, resolution-independent binary sidecar:
  yolo26n_pose_weights.fp16

Zero impact on `.aneb` v1 format. Works with any input resolution (256, 320, 416, 640).
"""
from __future__ import annotations

import argparse
import glob
import os
import struct
import sys
from pathlib import Path

_COMPILER_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _COMPILER_DIR.parent
if str(_COMPILER_DIR) not in sys.path:
    sys.path.insert(0, str(_COMPILER_DIR))

try:
    import numpy as np
except ImportError:
    _pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
    for p in sorted(glob.glob(f"/nix/store/*-python{_pyver}-numpy-*/lib/python{_pyver}/site-packages"), reverse=True):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import numpy as np

from compile_pose_bundle import YOLO26nPoseEngine, op_kind_for

FP16W_MAGIC = 0x57363259  # "Y26W"
FP16W_VERSION = 1

# Header: magic, version, num_ops, reserved (16 bytes)
HDR_FMT = "<4I"
# Entry: name[48], op_kind, cin, cout, kh, kw, stride, pad, groups, act_silu,
#        reserved, weight_off(u64), weight_elems(u32), bias_elems(u32), bias_off(u64)
# Size: 48 + 10*4 + 8 + 4 + 4 + 8 = 112 bytes
ENT_FMT = "<48s10IQ2IQ"


def align_up(v: int, a: int) -> int:
    return (v + a - 1) & ~(a - 1)


def export_weights(pt_path: str, out_path: str) -> None:
    # Resolution doesn't affect weights; use 320 just to parse the graph
    eng = YOLO26nPoseEngine(pt_path, img_size=320)
    ops = list(eng.convs.values())
    num_ops = len(ops)

    hdr_sz = struct.calcsize(HDR_FMT)
    ent_sz = struct.calcsize(ENT_FMT)
    assert hdr_sz == 16, f"Unexpected header size {hdr_sz}"
    assert ent_sz == 112, f"Unexpected entry size {ent_sz}"

    table_end = hdr_sz + num_ops * ent_sz
    cur_off = align_up(table_end, 16)
    entries = bytearray()
    payload = bytearray(b"\0" * (cur_off - table_end))

    total_params = 0
    n_silu = 0
    n_none = 0

    for op in ops:
        cout, cin_g, kh, kw = op.W.shape
        cin = cout if op.groups > 1 else cin_g
        kind = op_kind_for(op)
        act_silu = 1 if op.act == "silu" else 0
        if act_silu:
            n_silu += 1
        else:
            n_none += 1

        w_f16 = np.ascontiguousarray(op.W.astype(np.float16))
        b_f32 = np.ascontiguousarray(op.b.astype(np.float32))
        assert w_f16.size == cout * cin_g * kh * kw
        assert b_f32.size == cout
        total_params += w_f16.size + b_f32.size

        pad_w = align_up(cur_off, 16) - cur_off
        if pad_w:
            payload.extend(b"\0" * pad_w)
            cur_off += pad_w
        weight_off = cur_off
        w_bytes = w_f16.tobytes()
        payload.extend(w_bytes)
        cur_off += len(w_bytes)

        pad_b = align_up(cur_off, 16) - cur_off
        if pad_b:
            payload.extend(b"\0" * pad_b)
            cur_off += pad_b
        bias_off = cur_off
        b_bytes = b_f32.tobytes()
        payload.extend(b_bytes)
        cur_off += len(b_bytes)

        name_raw = op.name.encode("ascii")
        assert len(name_raw) < 48
        name_field = name_raw.ljust(48, b"\0")

        entries.extend(struct.pack(
            ENT_FMT,
            name_field,
            kind,
            cin,
            cout,
            kh,
            kw,
            op.stride,
            op.pad,
            op.groups,
            act_silu,
            0,  # reserved
            weight_off,
            w_f16.size,
            b_f32.size,
            bias_off,
        ))

    header = struct.pack(HDR_FMT, FP16W_MAGIC, FP16W_VERSION, num_ops, 0)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as fp:
        fp.write(header)
        fp.write(entries)
        fp.write(payload)

    total_bytes = len(header) + len(entries) + len(payload)
    assert total_bytes == cur_off
    print(f"Exported {num_ops} ops ({n_silu} SiLU, {n_none} linear) -> {out_path}")
    print(f"  Total params: {total_params:,} | File size: {total_bytes / (1024*1024):.2f} MiB ({total_bytes:,} bytes)")


def main():
    ap = argparse.ArgumentParser(description="Export BN-folded FP16 weights sidecar for YOLO26n-pose")
    ap.add_argument("--weights", default=str(_REPO_ROOT / "models" / "yolo26n-pose.pt"))
    ap.add_argument("--output", default=str(_REPO_ROOT / "models" / "yolo26n_pose_weights.fp16"))
    args = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    export_weights(args.weights, args.output)


if __name__ == "__main__":
    main()
