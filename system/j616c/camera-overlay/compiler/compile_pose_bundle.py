#!/usr/bin/env python3
"""
YOLO26n-pose AOT Compiler & Verifier for Linux Apple Neural Engine (M4 / H16).

Parses Ultralytics yolo26n-pose.pt (zero PyTorch), fuses Conv+BatchNorm, compiles
all 111 active Conv/DWConv layers (backbone + neck + Pose26 one2one head) into
H16G Mach-O HWX programs + 4 ABI-3 sections, writes a compact `.aneb` bundle
matching `reindeer/bundle_format.h`, and optionally verifies every layer and
end-to-end pose detection (boxes + head keypoints) on live `/dev/accel/accel0`
against an independent FP32 CPU reference.
"""
from __future__ import annotations

import argparse
import glob
import os
import struct
import sys
import time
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

from ane_h16 import ANERuntime, align_up
from yolo26_ane import (
    FusedConvOp,
    extract_fused_conv,
    letterbox_image,
    load_yolo26_checkpoint,
    maxpool2d_5x5_s1_p2,
    read_ane_stats,
    unscale_box,
    upsample_2x_nearest,
)

# ---------------------------------------------------------------------------
# Binary Bundle Format Constants (exact match to reindeer/bundle_format.h)
# ---------------------------------------------------------------------------
ANEB_MAGIC = 0x42454E41  # "ANEB"
ANEB_VERSION = 1

ANEB_OP_CONV1X1 = 0
ANEB_OP_CONV3X3_S1 = 1
ANEB_OP_CONV3X3_S2 = 2
ANEB_OP_DWCONV3X3_S1 = 3

OP_KIND_NAMES = {
    ANEB_OP_CONV1X1: "CONV1X1",
    ANEB_OP_CONV3X3_S1: "CONV3X3_S1",
    ANEB_OP_CONV3X3_S2: "CONV3X3_S2",
    ANEB_OP_DWCONV3X3_S1: "DWCONV3X3_S1",
}

# sizeof(AneBundleHeader) = 40 bytes
HEADER_FMT = "<10I"
# sizeof(AneOpEntry) = 160 bytes (note 4 bytes alignment padding before uint64_t sec_offs[4])
ENTRY_FMT = "<48s12IQ5I4x4Q"

COCO_KPT_NAMES = [
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
]
HEAD_KPT_INDICES = (0, 1, 2, 3, 4)


def op_kind_for(op: FusedConvOp) -> int:
    _, _, kh, kw = op.W.shape
    if op.groups > 1:
        assert kh == 3 and kw == 3 and op.stride == 1
        return ANEB_OP_DWCONV3X3_S1
    if op.stride == 2:
        assert kh == 3 and kw == 3
        return ANEB_OP_CONV3X3_S2
    if kh == 1 and kw == 1:
        return ANEB_OP_CONV1X1
    if kh == 3 and kw == 3 and op.stride == 1:
        return ANEB_OP_CONV3X3_S1
    raise ValueError(f"Unsupported conv op {op.name}: W={op.W.shape}, stride={op.stride}, groups={op.groups}")


def unscale_kpts(kpts_17x3: np.ndarray, meta) -> np.ndarray:
    orig_w, orig_h, scale, left, top = meta
    out = kpts_17x3.copy()
    out[:, 0] = np.clip((out[:, 0] - left) / scale, 0.0, orig_w)
    out[:, 1] = np.clip((out[:, 1] - top) / scale, 0.0, orig_h)
    return out


# ---------------------------------------------------------------------------
# YOLO26n-Pose Graph (Backbone + Neck + Pose26 one2one Head)
# ---------------------------------------------------------------------------
class YOLO26nPoseEngine:
    def __init__(self, pt_path: str, img_size: int = 320):
        assert img_size % 32 == 0 and img_size >= 64, f"img_size={img_size} must be a multiple of 32"
        self.img_size = img_size
        seq, self.class_names, read_tensor = load_yolo26_checkpoint(pt_path)
        self.convs: dict[str, FusedConvOp] = {}
        self.op_dims: dict[str, tuple[int, int, int, int]] = {}  # name -> (in_h, in_w, out_h, out_w)
        self.layers_meta = []
        self.num_classes = 1
        self.num_kpts = 17
        self.strides = [8, 16, 32]
        self._build_graph(seq, read_tensor)

    def _reg_conv(self, name: str, mod, read_tensor) -> FusedConvOp:
        op = extract_fused_conv(mod, name, read_tensor)
        assert name not in self.convs, f"Duplicate op name: {name}"
        self.convs[name] = op
        return op

    def _parse_bottleneck(self, mod, prefix: str, read_tensor):
        d = mod.__dict__
        return {
            "type": "Bottleneck",
            "add": bool(d.get("add", True)),
            "cv1": self._reg_conv(f"{prefix}.cv1", d["_modules"]["cv1"], read_tensor),
            "cv2": self._reg_conv(f"{prefix}.cv2", d["_modules"]["cv2"], read_tensor),
        }

    def _parse_c3k(self, mod, prefix: str, read_tensor):
        d = mod.__dict__
        m_mods = d["_modules"]["m"].__dict__["_modules"]
        return {
            "type": "C3k",
            "cv1": self._reg_conv(f"{prefix}.cv1", d["_modules"]["cv1"], read_tensor),
            "cv2": self._reg_conv(f"{prefix}.cv2", d["_modules"]["cv2"], read_tensor),
            "cv3": self._reg_conv(f"{prefix}.cv3", d["_modules"]["cv3"], read_tensor),
            "m": [self._parse_bottleneck(mv, f"{prefix}.m.{mk}", read_tensor) for mk, mv in m_mods.items()],
        }

    def _parse_psablock(self, mod, prefix: str, read_tensor):
        d = mod.__dict__
        attn = d["_modules"]["attn"].__dict__
        ffn = d["_modules"]["ffn"].__dict__["_modules"]
        return {
            "type": "PSABlock",
            "add": bool(d.get("add", True)),
            "num_heads": int(attn["num_heads"]),
            "head_dim": int(attn["head_dim"]),
            "key_dim": int(attn["key_dim"]),
            "scale": float(attn["scale"]),
            "qkv": self._reg_conv(f"{prefix}.attn.qkv", attn["_modules"]["qkv"], read_tensor),
            "pe": self._reg_conv(f"{prefix}.attn.pe", attn["_modules"]["pe"], read_tensor),
            "proj": self._reg_conv(f"{prefix}.attn.proj", attn["_modules"]["proj"], read_tensor),
            "ffn0": self._reg_conv(f"{prefix}.ffn.0", ffn["0"], read_tensor),
            "ffn1": self._reg_conv(f"{prefix}.ffn.1", ffn["1"], read_tensor),
        }

    def _parse_c3k2(self, mod, prefix: str, read_tensor):
        d = mod.__dict__
        blocks = []
        for mk, mv in d["_modules"]["m"].__dict__["_modules"].items():
            mcls = mv._cls.split(".")[-1]
            if mcls == "Bottleneck":
                blocks.append(self._parse_bottleneck(mv, f"{prefix}.m.{mk}", read_tensor))
            elif mcls == "C3k":
                blocks.append(self._parse_c3k(mv, f"{prefix}.m.{mk}", read_tensor))
            elif mcls == "Sequential":
                sub = []
                for sk, sv in mv.__dict__["_modules"].items():
                    scls = sv._cls.split(".")[-1]
                    if scls == "Bottleneck":
                        sub.append(self._parse_bottleneck(sv, f"{prefix}.m.{mk}.{sk}", read_tensor))
                    elif scls == "PSABlock":
                        sub.append(self._parse_psablock(sv, f"{prefix}.m.{mk}.{sk}", read_tensor))
                    else:
                        raise ValueError(f"Unexpected Sequential child {scls}")
                blocks.append({"type": "Sequential", "items": sub})
            else:
                raise ValueError(f"Unexpected C3k2 child {mcls}")
        return {
            "type": "C3k2",
            "c": int(d["c"]),
            "cv1": self._reg_conv(f"{prefix}.cv1", d["_modules"]["cv1"], read_tensor),
            "cv2": self._reg_conv(f"{prefix}.cv2", d["_modules"]["cv2"], read_tensor),
            "m": blocks,
        }

    def _build_graph(self, seq, read_tensor):
        for k, mod in seq.items():
            idx = int(k)
            cls = mod._cls.split(".")[-1]
            d = mod.__dict__
            f = d.get("f", -1)
            prefix = f"model.{idx}"
            if cls == "Conv":
                self.layers_meta.append({
                    "idx": idx, "from": f, "type": "Conv",
                    "op": self._reg_conv(prefix, mod, read_tensor),
                })
            elif cls == "C3k2":
                node = self._parse_c3k2(mod, prefix, read_tensor)
                node["idx"] = idx
                node["from"] = f
                self.layers_meta.append(node)
            elif cls == "SPPF":
                self.layers_meta.append({
                    "idx": idx, "from": f, "type": "SPPF",
                    "n": int(d.get("n", 3)),
                    "add": bool(d.get("add", True)),
                    "cv1": self._reg_conv(f"{prefix}.cv1", d["_modules"]["cv1"], read_tensor),
                    "cv2": self._reg_conv(f"{prefix}.cv2", d["_modules"]["cv2"], read_tensor),
                })
            elif cls == "C2PSA":
                m_mods = d["_modules"]["m"].__dict__["_modules"]
                self.layers_meta.append({
                    "idx": idx, "from": f, "type": "C2PSA",
                    "c": int(d["c"]),
                    "cv1": self._reg_conv(f"{prefix}.cv1", d["_modules"]["cv1"], read_tensor),
                    "cv2": self._reg_conv(f"{prefix}.cv2", d["_modules"]["cv2"], read_tensor),
                    "m": [self._parse_psablock(mv, f"{prefix}.m.{mk}", read_tensor) for mk, mv in m_mods.items()],
                })
            elif cls == "Upsample":
                self.layers_meta.append({"idx": idx, "from": f, "type": "Upsample"})
            elif cls == "Concat":
                self.layers_meta.append({"idx": idx, "from": f, "type": "Concat"})
            elif cls == "Pose26":
                # Active end-to-end one2one inference branches only
                # (ignore training-only cv2, cv3, cv4, cv4_kpts, cv4_sigma, flow_model, one2one_cv4_sigma)
                box_heads = []
                cls_heads = []
                kpt_feat_heads = []
                kpt_pred_heads = []
                mods = d["_modules"]
                o2o_cv2 = mods["one2one_cv2"].__dict__["_modules"]
                o2o_cv3 = mods["one2one_cv3"].__dict__["_modules"]
                o2o_cv4 = mods["one2one_cv4"].__dict__["_modules"]
                o2o_cv4_kpts = mods["one2one_cv4_kpts"].__dict__["_modules"]
                for s_idx in range(3):
                    bseq = o2o_cv2[str(s_idx)].__dict__["_modules"]
                    box_heads.append([
                        self._reg_conv(f"{prefix}.o2o_cv2.{s_idx}.0", bseq["0"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv2.{s_idx}.1", bseq["1"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv2.{s_idx}.2", bseq["2"], read_tensor),
                    ])
                    cseq = o2o_cv3[str(s_idx)].__dict__["_modules"]
                    c0 = cseq["0"].__dict__["_modules"]
                    c1 = cseq["1"].__dict__["_modules"]
                    cls_heads.append([
                        self._reg_conv(f"{prefix}.o2o_cv3.{s_idx}.0.0", c0["0"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv3.{s_idx}.0.1", c0["1"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv3.{s_idx}.1.0", c1["0"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv3.{s_idx}.1.1", c1["1"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv3.{s_idx}.2", cseq["2"], read_tensor),
                    ])
                    kseq = o2o_cv4[str(s_idx)].__dict__["_modules"]
                    kpt_feat_heads.append([
                        self._reg_conv(f"{prefix}.o2o_cv4.{s_idx}.0", kseq["0"], read_tensor),
                        self._reg_conv(f"{prefix}.o2o_cv4.{s_idx}.1", kseq["1"], read_tensor),
                    ])
                    kpt_pred_heads.append(
                        self._reg_conv(f"{prefix}.o2o_cv4_kpts.{s_idx}", o2o_cv4_kpts[str(s_idx)], read_tensor)
                    )

                strides = read_tensor(d["stride"]).astype(np.float32)
                kpt_shape = tuple(int(v) for v in d.get("kpt_shape", (17, 3)))
                self.num_classes = int(d["nc"])
                self.num_kpts = kpt_shape[0]
                self.strides = [int(round(float(s))) for s in strides]
                self.layers_meta.append({
                    "idx": idx, "from": f, "type": "Pose26",
                    "nc": self.num_classes,
                    "kpt_shape": kpt_shape,
                    "strides": strides,
                    "box_heads": box_heads,
                    "cls_heads": cls_heads,
                    "kpt_feat_heads": kpt_feat_heads,
                    "kpt_pred_heads": kpt_pred_heads,
                })
            else:
                raise ValueError(f"Unknown top-level module {cls}")

    def _compile_op(self, op: FusedConvOp, in_h: int, in_w: int) -> tuple[int, int]:
        out_h, out_w = op.compile_for_ane(in_h, in_w)
        self.op_dims[op.name] = (in_h, in_w, out_h, out_w)
        return out_h, out_w

    def compile_all_ane(self) -> tuple[int, int, float]:
        """Propagate shapes through YOLO26n-pose and compile all 111 Convs to H16G HWX."""
        t0 = time.perf_counter()
        shapes: list[tuple[int, int]] = []

        def compile_block(blk, h, w):
            bt = blk["type"]
            if bt == "Bottleneck":
                self._compile_op(blk["cv1"], h, w)
                self._compile_op(blk["cv2"], h, w)
            elif bt == "C3k":
                self._compile_op(blk["cv1"], h, w)
                self._compile_op(blk["cv2"], h, w)
                for sub in blk["m"]:
                    compile_block(sub, h, w)
                self._compile_op(blk["cv3"], h, w)
            elif bt == "PSABlock":
                self._compile_op(blk["qkv"], h, w)
                self._compile_op(blk["pe"], h, w)
                self._compile_op(blk["proj"], h, w)
                self._compile_op(blk["ffn0"], h, w)
                self._compile_op(blk["ffn1"], h, w)
            elif bt == "Sequential":
                for item in blk["items"]:
                    compile_block(item, h, w)

        cur_h = cur_w = self.img_size
        for node in self.layers_meta:
            nt = node["type"]
            f = node["from"]
            if isinstance(f, int):
                in_h, in_w = (cur_h, cur_w) if len(shapes) == 0 else shapes[f]
            else:
                in_h, in_w = shapes[f[0]]

            if nt == "Conv":
                out_h, out_w = self._compile_op(node["op"], in_h, in_w)
            elif nt == "C3k2":
                self._compile_op(node["cv1"], in_h, in_w)
                for blk in node["m"]:
                    compile_block(blk, in_h, in_w)
                self._compile_op(node["cv2"], in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "SPPF":
                self._compile_op(node["cv1"], in_h, in_w)
                self._compile_op(node["cv2"], in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "C2PSA":
                self._compile_op(node["cv1"], in_h, in_w)
                for blk in node["m"]:
                    compile_block(blk, in_h, in_w)
                self._compile_op(node["cv2"], in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "Upsample":
                out_h, out_w = in_h * 2, in_w * 2
            elif nt == "Concat":
                out_h, out_w = in_h, in_w
            elif nt == "Pose26":
                for s_idx, src_idx in enumerate(f):
                    sh, sw = shapes[src_idx]
                    for op in node["box_heads"][s_idx]:
                        self._compile_op(op, sh, sw)
                    for op in node["cls_heads"][s_idx]:
                        self._compile_op(op, sh, sw)
                    for op in node["kpt_feat_heads"][s_idx]:
                        self._compile_op(op, sh, sw)
                    self._compile_op(node["kpt_pred_heads"][s_idx], sh, sw)
                out_h, out_w = 0, 0
            shapes.append((out_h, out_w))

        assert len(self.op_dims) == len(self.convs), "Some ops were not compiled!"
        elapsed_ms = (time.perf_counter() - t0) * 1e3
        total_hwx_bytes = sum(len(op.compiled.hwx) for op in self.convs.values())
        return len(self.convs), total_hwx_bytes, elapsed_ms

    def _run_conv(self, op: FusedConvOp, x: np.ndarray, rt: ANERuntime | None) -> np.ndarray:
        return op.run_ane(rt, x) if rt is not None else op.run_cpu(x)

    def _run_block(self, blk, x: np.ndarray, rt: ANERuntime | None) -> np.ndarray:
        bt = blk["type"]
        if bt == "Bottleneck":
            y = self._run_conv(blk["cv2"], self._run_conv(blk["cv1"], x, rt), rt)
            return (x.astype(np.float32) + y.astype(np.float32)).astype(x.dtype) if blk["add"] else y
        elif bt == "C3k":
            y1 = self._run_conv(blk["cv1"], x, rt)
            for sub in blk["m"]:
                y1 = self._run_block(sub, y1, rt)
            y2 = self._run_conv(blk["cv2"], x, rt)
            return self._run_conv(blk["cv3"], np.concatenate([y1, y2], axis=1), rt)
        elif bt == "PSABlock":
            B, C, H, W = x.shape
            N = H * W
            nh, hd, kd, scale = blk["num_heads"], blk["head_dim"], blk["key_dim"], blk["scale"]
            qkv = self._run_conv(blk["qkv"], x, rt).astype(np.float32)
            qkv = qkv.reshape(B, nh, 2 * kd + hd, N)
            q = qkv[:, :, :kd, :]
            k = qkv[:, :, kd:2 * kd, :]
            v = qkv[:, :, 2 * kd:, :]
            scores = np.matmul((q * scale).transpose(0, 1, 3, 2), k)
            scores -= scores.max(axis=-1, keepdims=True)
            attn = np.exp(scores)
            attn /= attn.sum(axis=-1, keepdims=True)
            v_img = v.reshape(B, C, H, W)
            pe_out = self._run_conv(blk["pe"], v_img, rt).astype(np.float32)
            att_out = np.matmul(v, attn.transpose(0, 1, 3, 2)).reshape(B, C, H, W) + pe_out
            proj_out = self._run_conv(blk["proj"], att_out, rt).astype(np.float32)
            x1 = x.astype(np.float32) + proj_out if blk["add"] else proj_out
            ffn_out = self._run_conv(blk["ffn1"], self._run_conv(blk["ffn0"], x1, rt), rt).astype(np.float32)
            x2 = x1 + ffn_out if blk["add"] else ffn_out
            return x2.astype(x.dtype)
        elif bt == "Sequential":
            y = x
            for item in blk["items"]:
                y = self._run_block(item, y, rt)
            return y
        raise ValueError(f"Unknown block {bt}")

    def forward(
        self,
        img_nchw: np.ndarray,
        rt: ANERuntime | None = None,
        max_det: int = 300,
    ) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray]]:
        """
        Run full YOLO26n-pose forward pass (ANE if rt provided, else FP32 CPU).
        Returns:
          dets: [K, 6] (x1, y1, x2, y2, conf, cls)
          kpts: [K, 17, 3] (x, y, conf)
          raw_heads: dict with decoded boxes, probs, kpts across all anchors
        """
        dtype = np.float16 if rt is not None else np.float32
        x = img_nchw.astype(dtype, copy=False)
        outputs: list[np.ndarray] = []
        raw_heads: dict[str, np.ndarray] = {}
        dets_out = None
        kpts_out = None

        for node in self.layers_meta:
            nt = node["type"]
            f = node["from"]
            if len(outputs) == 0:
                inp = x
            elif isinstance(f, int):
                inp = outputs[f]
            else:
                inp = [outputs[i] for i in f]

            if nt == "Conv":
                out = self._run_conv(node["op"], inp, rt)
            elif nt == "C3k2":
                y0 = self._run_conv(node["cv1"], inp, rt)
                c = node["c"]
                parts = [y0[:, :c], y0[:, c:]]
                for blk in node["m"]:
                    parts.append(self._run_block(blk, parts[-1], rt))
                out = self._run_conv(node["cv2"], np.concatenate(parts, axis=1), rt)
            elif nt == "SPPF":
                y = [self._run_conv(node["cv1"], inp, rt)]
                for _ in range(node["n"]):
                    y.append(maxpool2d_5x5_s1_p2(y[-1]))
                out = self._run_conv(node["cv2"], np.concatenate(y, axis=1), rt)
                if node["add"]:
                    out = (out.astype(np.float32) + inp.astype(np.float32)).astype(dtype)
            elif nt == "C2PSA":
                y0 = self._run_conv(node["cv1"], inp, rt)
                c = node["c"]
                a, b = y0[:, :c], y0[:, c:]
                for blk in node["m"]:
                    b = self._run_block(blk, b, rt)
                out = self._run_conv(node["cv2"], np.concatenate([a, b], axis=1), rt)
            elif nt == "Upsample":
                out = upsample_2x_nearest(inp)
            elif nt == "Concat":
                out = np.concatenate(inp, axis=1)
            elif nt == "Pose26":
                box_list, cls_list, kpt_list, anchor_list, stride_list = [], [], [], [], []
                nk, ndim = node["kpt_shape"]
                for s_idx, feat in enumerate(inp):
                    _, _, h, w = feat.shape
                    b = feat
                    for op in node["box_heads"][s_idx]:
                        b = self._run_conv(op, b, rt)
                    c_out = feat
                    for op in node["cls_heads"][s_idx]:
                        c_out = self._run_conv(op, c_out, rt)
                    kf = feat
                    for op in node["kpt_feat_heads"][s_idx]:
                        kf = self._run_conv(op, kf, rt)
                    kp = self._run_conv(node["kpt_pred_heads"][s_idx], kf, rt)

                    box_list.append(b.astype(np.float32).reshape(1, 4, -1))
                    cls_list.append(c_out.astype(np.float32).reshape(1, node["nc"], -1))
                    kpt_list.append(kp.astype(np.float32).reshape(1, nk, ndim, -1))

                    sx = np.arange(w, dtype=np.float32) + 0.5
                    sy = np.arange(h, dtype=np.float32) + 0.5
                    gy, gx = np.meshgrid(sy, sx, indexing="ij")
                    anc = np.stack([gx.reshape(-1), gy.reshape(-1)], axis=0)  # [2, H*W]
                    anchor_list.append(anc)
                    stride_list.append(np.full((1, h * w), node["strides"][s_idx], dtype=np.float32))

                boxes_raw = np.concatenate(box_list, axis=2)              # [1, 4, N]
                scores_raw = np.concatenate(cls_list, axis=2)             # [1, 1, N]
                kpts_raw = np.concatenate(kpt_list, axis=3)               # [1, 17, 3, N]
                anchors = np.concatenate(anchor_list, axis=1)[None, :, :] # [1, 2, N]
                strides = np.concatenate(stride_list, axis=1)[None, :, :] # [1, 1, N]

                # Box decode: dist2bbox (xyxy, end2end=True, reg_max=1)
                x1y1 = (anchors - boxes_raw[:, :2, :]) * strides
                x2y2 = (anchors + boxes_raw[:, 2:, :]) * strides
                dboxes = np.concatenate([x1y1, x2y2], axis=1)             # [1, 4, N]
                probs = 1.0 / (1.0 + np.exp(-np.clip(scores_raw, -40.0, 40.0)))

                # Pose26.kpts_decode:
                # kpt_x = (raw_x + anchor_x) * stride
                # kpt_y = (raw_y + anchor_y) * stride
                # kpt_conf = sigmoid(raw_conf)
                kpt_xy = (kpts_raw[:, :, :2, :] + anchors[:, None, :, :]) * strides[:, None, :, :]
                kpt_conf = 1.0 / (1.0 + np.exp(-np.clip(kpts_raw[:, :, 2:3, :], -40.0, 40.0)))
                dkpts = np.concatenate([kpt_xy, kpt_conf], axis=2)        # [1, 17, 3, N]

                raw_heads["boxes"] = dboxes
                raw_heads["probs"] = probs
                raw_heads["kpts"] = dkpts

                # End-to-end NMS-free top-k selection
                boxes_n = dboxes[0].T                 # [N, 4]
                scores_n = probs[0].T                 # [N, nc]
                kpts_n = dkpts[0].transpose(2, 0, 1)  # [N, 17, 3]
                k = min(max_det, scores_n.shape[0])
                max_scores = scores_n.max(axis=1)
                ori_idx = np.argpartition(-max_scores, k - 1)[:k]
                ori_idx = ori_idx[np.argsort(-max_scores[ori_idx])]
                sub_scores = scores_n[ori_idx]        # [k, nc]
                flat = sub_scores.reshape(-1)
                top_flat = np.argpartition(-flat, k - 1)[:k]
                top_flat = top_flat[np.argsort(-flat[top_flat])]
                det_scores = flat[top_flat]
                det_cls = top_flat % node["nc"]
                det_anc = ori_idx[top_flat // node["nc"]]
                det_boxes = boxes_n[det_anc]
                dets_out = np.concatenate(
                    [det_boxes, det_scores[:, None], det_cls[:, None].astype(np.float32)], axis=1
                )
                kpts_out = kpts_n[det_anc]            # [k, 17, 3]
                out = dets_out
            outputs.append(out)

        return dets_out, kpts_out, raw_heads


# ---------------------------------------------------------------------------
# .aneb Binary Bundle Writer & Reader Verification
# ---------------------------------------------------------------------------
def write_aneb_bundle(out_path: str, engine: YOLO26nPoseEngine) -> int:
    ops = list(engine.convs.values())
    num_ops = len(ops)
    header_size = struct.calcsize(HEADER_FMT)
    entry_size = struct.calcsize(ENTRY_FMT)
    assert header_size == 40, f"Unexpected AneBundleHeader size {header_size}"
    assert entry_size == 160, f"Unexpected AneOpEntry size {entry_size}"

    table_end = header_size + num_ops * entry_size
    cur_off = align_up(table_end, 8)

    entries_bytes = bytearray()
    payload = bytearray()
    if cur_off > table_end:
        payload.extend(b"\0" * (cur_off - table_end))

    for op in ops:
        c = op.compiled
        assert c is not None
        in_h, in_w, out_h, out_w = engine.op_dims[op.name]
        kind = op_kind_for(op)
        cin_logical = op.W.shape[0] if op.groups > 1 else op.W.shape[1]
        cout_logical = op.W.shape[0]
        cout_padded = c.out_shape[1]
        ane_in_c = c.in_shape[1]
        ane_in_row_el = c.in_row_elems
        ane_out_row_el = c.out_row_elems

        name_raw = op.name.encode("ascii")
        assert len(name_raw) < 48, f"Op name too long ({len(name_raw)} >= 48): {op.name}"
        name_field = name_raw.ljust(48, b"\0")

        # Align & append HWX blob
        pad = align_up(cur_off, 8) - cur_off
        if pad:
            payload.extend(b"\0" * pad)
            cur_off += pad
        hwx_off = cur_off
        hwx_size = len(c.hwx)
        payload.extend(c.hwx)
        cur_off += hwx_size

        # Align & append 4 ABI-3 auxiliary sections
        sec_offs = []
        sec_sizes = []
        assert len(c.sections) == 4
        for sec in c.sections:
            pad = align_up(cur_off, 8) - cur_off
            if pad:
                payload.extend(b"\0" * pad)
                cur_off += pad
            sec_offs.append(cur_off)
            sec_sizes.append(len(sec))
            payload.extend(sec)
            cur_off += len(sec)

        entry = struct.pack(
            ENTRY_FMT,
            name_field,
            kind,
            cin_logical,
            cout_logical,
            cout_padded,
            in_h,
            in_w,
            out_h,
            out_w,
            ane_in_c,
            ane_in_row_el,
            ane_out_row_el,
            0,  # reserved
            hwx_off,
            hwx_size,
            sec_sizes[0],
            sec_sizes[1],
            sec_sizes[2],
            sec_sizes[3],
            sec_offs[0],
            sec_offs[1],
            sec_offs[2],
            sec_offs[3],
        )
        entries_bytes.extend(entry)

    header = struct.pack(
        HEADER_FMT,
        ANEB_MAGIC,
        ANEB_VERSION,
        engine.img_size,
        num_ops,
        engine.num_classes,
        engine.num_kpts,
        engine.strides[0],
        engine.strides[1],
        engine.strides[2],
        0,  # reserved
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as fp:
        fp.write(header)
        fp.write(entries_bytes)
        fp.write(payload)

    total_bytes = len(header) + len(entries_bytes) + len(payload)
    assert total_bytes == cur_off
    return total_bytes


def verify_aneb_bundle(bundle_path: str, engine: YOLO26nPoseEngine) -> None:
    """Round-trip read-back check of the generated .aneb binary against in-memory ops."""
    data = open(bundle_path, "rb").read()
    hdr = struct.unpack_from(HEADER_FMT, data, 0)
    magic, ver, img_sz, num_ops, nc, nkpts, s0, s1, s2, rsv = hdr
    assert magic == ANEB_MAGIC and ver == ANEB_VERSION
    assert img_sz == engine.img_size and num_ops == len(engine.convs)
    assert nc == engine.num_classes and nkpts == engine.num_kpts
    assert [s0, s1, s2] == engine.strides and rsv == 0

    ops = list(engine.convs.values())
    hdr_sz = struct.calcsize(HEADER_FMT)
    ent_sz = struct.calcsize(ENTRY_FMT)
    for i, op in enumerate(ops):
        rec = struct.unpack_from(ENTRY_FMT, data, hdr_sz + i * ent_sz)
        name = rec[0].split(b"\0", 1)[0].decode("ascii")
        assert name == op.name, f"Entry {i} name mismatch: {name} != {op.name}"
        hwx_off = rec[13]
        hwx_sz = rec[14]
        sec_szs = rec[15:19]
        sec_offs = rec[19:23]
        assert hwx_off % 8 == 0
        assert data[hwx_off:hwx_off + hwx_sz] == op.compiled.hwx
        for k in range(4):
            assert sec_offs[k] % 8 == 0
            assert data[sec_offs[k]:sec_offs[k] + sec_szs[k]] == op.compiled.sections[k]


def verify_all_layers_ane(engine: YOLO26nPoseEngine, rt: ANERuntime) -> tuple[float, float, str]:
    """Run every single one of the 111 compiled ops on live /dev/accel/accel0 vs FP32 CPU."""
    rng = np.random.default_rng(1234)
    worst_max = 0.0
    worst_mean = 0.0
    worst_name = ""
    for op in engine.convs.values():
        in_h, in_w, _, _ = engine.op_dims[op.name]
        cin = op.W.shape[0] if op.groups > 1 else op.W.shape[1]
        x = (rng.standard_normal((1, cin, in_h, in_w)) * 0.25).astype(np.float32)
        y_cpu = op.run_cpu(x)
        y_ane = op.run_ane(rt, x).astype(np.float32)
        assert y_ane.shape == y_cpu.shape, f"Shape mismatch in {op.name}: {y_ane.shape} vs {y_cpu.shape}"
        assert np.all(np.isfinite(y_ane)), f"Non-finite output in {op.name}!"
        diff = np.abs(y_ane - y_cpu)
        mx = float(diff.max())
        mn = float(diff.mean())
        if mx > worst_max:
            worst_max = mx
            worst_name = op.name
        if mn > worst_mean:
            worst_mean = mn
    return worst_max, worst_mean, worst_name


def print_ops_table(engine: YOLO26nPoseEngine) -> None:
    print(f"\n=== All {len(engine.convs)} Compiled Ops (img_size={engine.img_size}) ===")
    print(f"{'#':>3}  {'Name':<26} {'Kind':<12} {'Cin':>4} {'Cout':>4} {'PadC':>4} {'InHW':>9} {'OutHW':>9} {'RowEl':>5} {'HWX':>9}")
    for i, op in enumerate(engine.convs.values()):
        c = op.compiled
        in_h, in_w, out_h, out_w = engine.op_dims[op.name]
        kind = OP_KIND_NAMES[op_kind_for(op)]
        cin = op.W.shape[0] if op.groups > 1 else op.W.shape[1]
        cout = op.W.shape[0]
        print(
            f"{i:3d}  {op.name:<26} {kind:<12} {cin:4d} {cout:4d} {c.out_shape[1]:4d} "
            f"{in_h:4d}x{in_w:<4d} {out_h:4d}x{out_w:<4d} {c.out_row_elems:5d} {len(c.hwx):9d}"
        )


def main():
    ap = argparse.ArgumentParser(description="Compile YOLO26n-pose to H16G .aneb bundle and verify on live ANE")
    ap.add_argument("--weights", default=str(_REPO_ROOT / "models" / "yolo26n-pose.pt"))
    ap.add_argument("--size", type=int, default=320, help="Square input resolution (e.g., 320, 416, 640)")
    ap.add_argument("--output", default=None, help="Output .aneb path (default: models/yolo26n_pose_{size}.aneb)")
    ap.add_argument("--image", default=str(_REPO_ROOT / "models" / "bus.jpg"))
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--runs", type=int, default=5, help="Warm ANE runs for timing & ane_stats")
    ap.add_argument("--verify-cpu", action="store_true", help="Verify all 111 layers + full bus.jpg ANE vs CPU")
    ap.add_argument("--list-ops", action="store_true", help="Print table of all compiled ops")
    args = ap.parse_args()

    out_path = args.output or str(_REPO_ROOT / "models" / f"yolo26n_pose_{args.size}.aneb")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    print(f"[1/4] Parsing YOLO26n-pose checkpoint (zero PyTorch): {args.weights}")
    engine = YOLO26nPoseEngine(args.weights, img_size=args.size)
    print(f"      Parsed {len(engine.layers_meta)} top-level modules, {len(engine.convs)} active Conv/DWConv ops, "
          f"nc={engine.num_classes}, kpts={engine.num_kpts}, strides={engine.strides}")

    print(f"[2/4] Compiling all {len(engine.convs)} ops to H16G HWX at {args.size}x{args.size}...")
    n_ops, hwx_bytes, compile_ms = engine.compile_all_ane()
    print(f"      Compiled {n_ops} HWX programs ({hwx_bytes / (1024 * 1024):.2f} MiB HWX) in {compile_ms:.1f} ms")

    if args.list_ops:
        print_ops_table(engine)

    print(f"[3/4] Writing binary bundle: {out_path}")
    bundle_bytes = write_aneb_bundle(out_path, engine)
    verify_aneb_bundle(out_path, engine)
    print(f"      Wrote & verified {out_path} ({bundle_bytes / (1024 * 1024):.2f} MiB, {bundle_bytes} bytes)")

    if not args.verify_cpu:
        return

    print(f"[4/4] Live /dev/accel/accel0 verification at {args.size}x{args.size}...")
    rt = ANERuntime("/dev/accel/accel0", max_resident=128)
    caps = rt.get_caps()
    print(f"      Device: /dev/accel/accel0 ABI={caps['abi_version']} chip_family=H{caps['chip_family']}")

    try:
        # 4a. Layer-by-layer test of all 111 compiled ops
        t0 = time.perf_counter()
        w_max, w_mean, w_name = verify_all_layers_ane(engine, rt)
        t_layers = (time.perf_counter() - t0) * 1e3
        print(f"      Per-layer check ({n_ops}/{n_ops} ops PASSED in {t_layers:.1f} ms): "
              f"resident={len(rt._resident)}/{n_ops}, worst max_abs_err={w_max:.5f} ({w_name}), worst mean_abs_err={w_mean:.6f}")

        # 4b. End-to-end inference on bus.jpg (ANE + warm benchmark)
        img_nchw, meta = letterbox_image(args.image, size=args.size)
        print(f"      Preprocessed {args.image} ({meta[0]}x{meta[1]}) -> [1, 3, {args.size}, {args.size}]")

        # Warm-up 1 full pass
        dets_ane, kpts_ane, raw_ane = engine.forward(img_nchw, rt=rt)

        # Measure warm runs + hardware ane_stats busy_ns
        warm_ms = []
        hw_before = read_ane_stats()
        for _ in range(args.runs):
            t0 = time.perf_counter()
            dets_ane, kpts_ane, raw_ane = engine.forward(img_nchw, rt=rt)
            warm_ms.append((time.perf_counter() - t0) * 1e3)
        hw_after = read_ane_stats()
        hw_jobs = hw_after.get("jobs", 0) - hw_before.get("jobs", 0)
        hw_busy_ns = hw_after.get("busy_ns", 0) - hw_before.get("busy_ns", 0)
        busy_ns_per_frame = hw_busy_ns / args.runs
        print(f"      Warm ANE ({args.runs} runs): wall median={np.median(warm_ms):.2f} ms, min={np.min(warm_ms):.2f} ms")
        print(f"      ane_stats: +{hw_jobs} jobs ({hw_jobs // args.runs}/frame), "
              f"busy_ns/frame={busy_ns_per_frame:,.0f} ns ({busy_ns_per_frame / 1e6:.3f} ms/frame)")

        # 4c. Independent FP32 CPU reference
        t0 = time.perf_counter()
        dets_cpu, kpts_cpu, raw_cpu = engine.forward(img_nchw, rt=None)
        t_cpu = (time.perf_counter() - t0) * 1e3
        print(f"      FP32 CPU reference finished in {t_cpu:.1f} ms")

        ane_mask = dets_ane[:, 4] >= args.conf
        cpu_mask = dets_cpu[:, 4] >= args.conf
        ane_dets, ane_kpts = dets_ane[ane_mask], kpts_ane[ane_mask]
        cpu_dets, cpu_kpts = dets_cpu[cpu_mask], kpts_cpu[cpu_mask]

        print(f"\n=== Detections on {os.path.basename(args.image)} at {args.size}x{args.size} (conf >= {args.conf}) ===")
        print(f"ANE detected {len(ane_dets)} person(s), CPU detected {len(cpu_dets)} person(s)")

        for label, d_arr, k_arr in (("ANE FP16", ane_dets, ane_kpts), ("CPU FP32", cpu_dets, cpu_kpts)):
            print(f"\n--- {label} ---")
            for i in range(len(d_arr)):
                x1, y1, x2, y2 = unscale_box(d_arr[i, :4], meta)
                conf = d_arr[i, 4]
                uk = unscale_kpts(k_arr[i], meta)
                head_str = " | ".join(
                    f"{COCO_KPT_NAMES[j]}=({uk[j,0]:5.1f},{uk[j,1]:5.1f},c={uk[j,2]:.2f})"
                    for j in HEAD_KPT_INDICES
                )
                print(f"  [{i+1}] person conf={conf:.4f} box=[{x1:5.1f},{y1:5.1f},{x2:5.1f},{y2:5.1f}]")
                print(f"      head: {head_str}")

        # Match each CPU detection to closest ANE detection by box IoU / center distance
        print(f"\n=== ANE FP16 vs CPU FP32 Agreement (orig image pixel coords) ===")
        prob_diff = float(np.max(np.abs(raw_ane["probs"] - raw_cpu["probs"])))
        prob_mean = float(np.mean(np.abs(raw_ane["probs"] - raw_cpu["probs"])))
        print(f"  All-anchor person prob tensor ({raw_ane['probs'].shape[-1]} anchors): "
              f"mean_abs_err={prob_mean:.6f}, max_abs_err={prob_diff:.6f}")

        if len(cpu_dets) > 0 and len(ane_dets) > 0:
            for i in range(len(cpu_dets)):
                cb = np.array(unscale_box(cpu_dets[i, :4], meta))
                # find nearest ANE box
                best_j = min(
                    range(len(ane_dets)),
                    key=lambda j: float(np.abs(np.array(unscale_box(ane_dets[j, :4], meta)) - cb).mean()),
                )
                ab = np.array(unscale_box(ane_dets[best_j, :4], meta))
                box_err = float(np.max(np.abs(ab - cb)))
                conf_err = float(abs(ane_dets[best_j, 4] - cpu_dets[i, 4]))
                ak = unscale_kpts(ane_kpts[best_j], meta)[list(HEAD_KPT_INDICES)]
                ck = unscale_kpts(cpu_kpts[i], meta)[list(HEAD_KPT_INDICES)]
                kpt_xy_err = np.linalg.norm(ak[:, :2] - ck[:, :2], axis=1)
                kpt_c_err = np.abs(ak[:, 2] - ck[:, 2])
                print(f"  Person {i+1}: conf_diff={conf_err:.4f}, box_max_px_err={box_err:.2f} px, "
                      f"head_kpt_px_err mean={kpt_xy_err.mean():.2f} px max={kpt_xy_err.max():.2f} px, "
                      f"head_kpt_conf_max_err={kpt_c_err.max():.4f}")
    finally:
        rt.close()


if __name__ == "__main__":
    main()
