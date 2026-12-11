#!/usr/bin/env python3
"""
YOLO26n Inference Engine on Linux Apple Neural Engine (M4 / H16) — Zero CoreML, Zero PyTorch.

Loads Ultralytics yolo26n.pt directly from its ZIP/pickle storage, fuses Conv+BatchNorm,
compiles all 102 active Conv/DWConv layers into native H16G Mach-O HWX programs with fused
per-channel bias and fused hardware SiLU LUT, executes them on /dev/accel/accel0 (ABI 3),
and verifies every detection against an independent FP32 CPU reference.
"""
from __future__ import annotations

import argparse
import glob
import io
import os
import pickle
import sys
import time
import zipfile
from collections import OrderedDict
from pathlib import Path

_COMPILER_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _COMPILER_DIR.parent
if str(_COMPILER_DIR) not in sys.path:
    sys.path.insert(0, str(_COMPILER_DIR))

_pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
try:
    import numpy as np
except ImportError:
    for p in sorted(glob.glob(f"/nix/store/*-python{_pyver}-numpy-*/lib/python{_pyver}/site-packages"), reverse=True):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import numpy as np

try:
    from PIL import Image
except ImportError:
    for p in sorted(glob.glob(f"/nix/store/*-python{_pyver}-pillow-*/lib/python{_pyver}/site-packages"), reverse=True):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    from PIL import Image

from ane_h16 import ANERuntime, CompiledHWX, compile_conv2d, compile_dwconv3x3

# ---------------------------------------------------------------------------
# Pure-Python PyTorch .pt Archive Reader (zero torch dependency)
# ---------------------------------------------------------------------------
DTYPE_MAP = {
    "FloatStorage": np.float32,
    "HalfStorage": np.float16,
    "DoubleStorage": np.float64,
    "LongStorage": np.int64,
    "IntStorage": np.int32,
    "ByteStorage": np.uint8,
    "BoolStorage": np.bool_,
}


class _Storage:
    def __init__(self, dtype, key, n):
        self.dtype = dtype
        self.key = key
        self.n = n


class _TensorStub:
    def __init__(self, storage, offset, shape, stride):
        self.storage = storage
        self.offset = offset
        self.shape = tuple(shape)
        self.stride = tuple(stride)


def _rebuild_tensor_v2(storage, storage_offset, size, stride, requires_grad, backward_hooks, metadata=None):
    return _TensorStub(storage, storage_offset, size, stride)


def _rebuild_parameter(data, requires_grad, backward_hooks):
    return data


class _DummyModule:
    def __init__(self, *args, **kwargs):
        self._args = args

    def __setstate__(self, state):
        if isinstance(state, dict):
            self.__dict__.update(state)
        else:
            self._state = state


def load_yolo26_checkpoint(pt_path: str):
    """Parse yolo26n.pt and materialize all tensors as NumPy arrays."""
    z = zipfile.ZipFile(pt_path, "r")
    prefix = z.namelist()[0].split("/")[0]
    data_pkl = z.read(f"{prefix}/data.pkl")

    cls_cache = {}

    class Unpickler(pickle.Unpickler):
        def find_class(self, module, name):
            if module == "torch._utils" and name == "_rebuild_tensor_v2":
                return _rebuild_tensor_v2
            if module == "torch._utils" and name == "_rebuild_parameter":
                return _rebuild_parameter
            if module == "collections" and name == "OrderedDict":
                return OrderedDict
            if module == "builtins":
                return getattr(__builtins__, name) if hasattr(__builtins__, name) else __builtins__[name]
            if module == "torch" and name in DTYPE_MAP:
                return DTYPE_MAP[name]
            key = f"{module}.{name}"
            if key not in cls_cache:
                cls_cache[key] = type(name, (_DummyModule,), {"_cls": key})
            return cls_cache[key]

        def persistent_load(self, pid):
            _, dtype, key, _loc, size = pid
            return _Storage(dtype, key, size)

    ckpt = Unpickler(io.BytesIO(data_pkl)).load()
    storage_cache: dict[str, np.ndarray] = {}

    def read_tensor(stub: _TensorStub | None) -> np.ndarray | None:
        if stub is None:
            return None
        key = stub.storage.key
        if key not in storage_cache:
            raw = z.read(f"{prefix}/data/{key}")
            storage_cache[key] = np.frombuffer(raw, dtype=stub.storage.dtype)
        flat = storage_cache[key]
        if len(stub.shape) == 0:
            return np.array(flat[stub.offset], dtype=stub.storage.dtype)
        # Contiguous slice (all YOLO weights/BN stats are contiguous)
        n_elem = int(np.prod(stub.shape))
        return flat[stub.offset:stub.offset + n_elem].reshape(stub.shape).copy()

    model = ckpt["model"]
    class_names = model.__dict__.get("names", {})
    seq = model.__dict__["_modules"]["model"].__dict__["_modules"]
    return seq, class_names, read_tensor


# ---------------------------------------------------------------------------
# Fused Conv Layer Descriptor (works on BOTH ANE and FP32 CPU reference)
# ---------------------------------------------------------------------------
class FusedConvOp:
    def __init__(self, name: str, W: np.ndarray, b: np.ndarray, stride: int, pad: int, groups: int, act: str):
        self.name = name
        self.W = W.astype(np.float32)          # [Cout, Cin/g, Kh, Kw]
        self.b = b.astype(np.float32)          # [Cout]
        self.stride = stride
        self.pad = pad
        self.groups = groups
        self.act = act                         # "silu" or "none"
        self.compiled: CompiledHWX | None = None
        self.is_stride2_im2col = False

    def compile_for_ane(self, in_h: int, in_w: int) -> tuple[int, int]:
        """Compile this layer to an H16G HWX binary for input spatial (in_h, in_w)."""
        cout, cin_per_g, kh, kw = self.W.shape
        silu = (self.act == "silu")
        if self.groups > 1:
            assert self.groups == cout and cin_per_g == 1 and kh == 3 and self.stride == 1
            self.compiled = compile_dwconv3x3(self.name, self.W, self.b, in_h, in_w, silu=silu)
            return in_h, in_w
        elif self.stride == 2:
            assert kh == 3 and kw == 3 and self.pad == 1
            out_h, out_w = in_h // 2, in_w // 2
            # Stride-2 3x3 Conv lowered to exact im2col + 1x1 Conv on ANE!
            W_1x1 = self.W.reshape(cout, cin_per_g * 9, 1, 1)
            self.compiled = compile_conv2d(self.name, W_1x1, self.b, out_h, out_w, silu=silu)
            self.is_stride2_im2col = True
            return out_h, out_w
        else:
            assert self.stride == 1 and kh in (1, 3)
            self.compiled = compile_conv2d(self.name, self.W, self.b, in_h, in_w, silu=silu)
            return in_h, in_w

    def run_ane(self, rt: ANERuntime, x: np.ndarray) -> np.ndarray:
        """Execute on live M4 Max ANE (/dev/accel/accel0)."""
        assert self.compiled is not None
        x16 = x.astype(np.float16, copy=False)
        if self.is_stride2_im2col:
            # Fast vectorized stride-2 3x3 im2col: [1, C, 2H, 2W] -> [1, C*9, H, W]
            _, c, h2, w2 = x16.shape
            ho, wo = h2 // 2, w2 // 2
            xp = np.pad(x16, ((0, 0), (0, 0), (1, 1), (1, 1)))
            cols = np.empty((1, c, 9, ho, wo), dtype=np.float16)
            t = 0
            for ky in range(3):
                for kx in range(3):
                    cols[:, :, t] = xp[:, :, ky:ky + h2:2, kx:kx + w2:2]
                    t += 1
            x_in = cols.reshape(1, c * 9, ho, wo)
        else:
            x_in = x16
        return rt.execute(self.compiled, x_in)

    def run_cpu(self, x: np.ndarray) -> np.ndarray:
        """Exact FP32 NumPy CPU reference."""
        xf = x.astype(np.float32, copy=False)
        _, cin, h, w = xf.shape
        cout, cin_g, kh, kw = self.W.shape
        if self.groups > 1:
            # Depthwise 3x3
            xp = np.pad(xf, ((0, 0), (0, 0), (1, 1), (1, 1)))
            y = np.zeros((1, cout, h, w), dtype=np.float32)
            W_dw = self.W[:, 0, :, :]
            for ky in range(3):
                for kx in range(3):
                    y += W_dw[:, ky, kx].reshape(1, cout, 1, 1) * xp[:, :, ky:ky + h, kx:kx + w]
        elif kh == 1:
            # 1x1 conv -> matrix multiply [Cout, Cin] @ [Cin, H*W]
            y = (self.W[:, :, 0, 0] @ xf.reshape(cin, h * w)).reshape(1, cout, h, w)
        else:
            s = self.stride
            ho, wo = h // s, w // s
            xp = np.pad(xf, ((0, 0), (0, 0), (self.pad, self.pad), (self.pad, self.pad)))
            cols = np.empty((cin, 9, ho * wo), dtype=np.float32)
            t = 0
            for ky in range(3):
                for kx in range(3):
                    cols[:, t, :] = xp[0, :, ky:ky + h:s, kx:kx + w:s].reshape(cin, ho * wo)
                    t += 1
            y = (self.W.reshape(cout, cin * 9) @ cols.reshape(cin * 9, ho * wo)).reshape(1, cout, ho, wo)
        y += self.b.reshape(1, cout, 1, 1)
        if self.act == "silu":
            y = y / (1.0 + np.exp(-np.clip(y, -40.0, 40.0)))
        return y


def extract_fused_conv(mod, name: str, read_tensor) -> FusedConvOp:
    """Extract Conv (Conv2d + BatchNorm2d + SiLU/Identity) or bare Conv2d and fuse BN."""
    cls = mod._cls.split(".")[-1]
    d = mod.__dict__
    if cls == "Conv2d":
        W = read_tensor(d["_parameters"]["weight"]).astype(np.float32)
        b_stub = d["_parameters"].get("bias")
        b = read_tensor(b_stub).astype(np.float32) if b_stub is not None else np.zeros(W.shape[0], dtype=np.float32)
        stride = d.get("stride", (1, 1))[0]
        pad = d.get("padding", (0, 0))[0]
        groups = d.get("groups", 1)
        return FusedConvOp(name, W, b, stride, pad, groups, "none")

    # Ultralytics Conv / DWConv wrapper
    c_mod = d["_modules"]["conv"]
    bn_mod = d["_modules"].get("bn")
    act_mod = d["_modules"].get("act")
    cd = c_mod.__dict__
    W = read_tensor(cd["_parameters"]["weight"]).astype(np.float32)
    b_stub = cd["_parameters"].get("bias")
    b = read_tensor(b_stub).astype(np.float32) if b_stub is not None else np.zeros(W.shape[0], dtype=np.float32)
    stride = cd.get("stride", (1, 1))[0]
    pad = cd.get("padding", (0, 0))[0]
    groups = cd.get("groups", 1)

    if bn_mod is not None:
        bd = bn_mod.__dict__
        gamma = read_tensor(bd["_parameters"]["weight"]).astype(np.float32)
        beta = read_tensor(bd["_parameters"]["bias"]).astype(np.float32)
        mean = read_tensor(bd["_buffers"]["running_mean"]).astype(np.float32)
        var = read_tensor(bd["_buffers"]["running_var"]).astype(np.float32)
        eps = float(bd.get("eps", 1e-3))
        scale = gamma / np.sqrt(var + eps)
        W = W * scale.reshape(-1, 1, 1, 1)
        b = (b - mean) * scale + beta

    act_cls = act_mod._cls.split(".")[-1] if act_mod is not None else "Identity"
    act = "silu" if act_cls == "SiLU" else "none"
    return FusedConvOp(name, W, b, stride, pad, groups, act)


# ---------------------------------------------------------------------------
# YOLO26n Full Model Graph (Compiled for H16 ANE + CPU Reference)
# ---------------------------------------------------------------------------
def maxpool2d_5x5_s1_p2(x: np.ndarray) -> np.ndarray:
    """Separable 5x5 MaxPool (stride=1, pad=2) — bit-exact to square 5x5 MaxPool."""
    xp = np.pad(x, ((0, 0), (0, 0), (0, 0), (2, 2)), mode="constant", constant_values=-np.inf)
    w = x.shape[3]
    t = np.maximum(np.maximum(xp[:, :, :, 0:w], xp[:, :, :, 1:w + 1]),
                   np.maximum(xp[:, :, :, 2:w + 2], xp[:, :, :, 3:w + 3]))
    t = np.maximum(t, xp[:, :, :, 4:w + 4])
    tp = np.pad(t, ((0, 0), (0, 0), (2, 2), (0, 0)), mode="constant", constant_values=-np.inf)
    h = x.shape[2]
    y = np.maximum(np.maximum(tp[:, :, 0:h, :], tp[:, :, 1:h + 1, :]),
                   np.maximum(tp[:, :, 2:h + 2, :], tp[:, :, 3:h + 3, :]))
    return np.maximum(y, tp[:, :, 4:h + 4, :])


def upsample_2x_nearest(x: np.ndarray) -> np.ndarray:
    return np.repeat(np.repeat(x, 2, axis=2), 2, axis=3)


class YOLO26nEngine:
    def __init__(self, pt_path: str, img_size: int = 640):
        self.img_size = img_size
        seq, self.class_names, read_tensor = load_yolo26_checkpoint(pt_path)
        self.convs: dict[str, FusedConvOp] = {}
        self.layers_meta = []
        self._build_graph(seq, read_tensor)

    def _reg_conv(self, name: str, mod, read_tensor) -> FusedConvOp:
        op = extract_fused_conv(mod, name, read_tensor)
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
                self.layers_meta.append({"idx": idx, "from": f, "type": "Conv",
                                         "op": self._reg_conv(prefix, mod, read_tensor)})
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
            elif cls == "Detect":
                # Use one2one (native end-to-end NMS-free YOLO26 head!)
                box_heads = []
                cls_heads = []
                o2o_cv2 = d["_modules"]["one2one_cv2"].__dict__["_modules"]
                o2o_cv3 = d["_modules"]["one2one_cv3"].__dict__["_modules"]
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
                strides = read_tensor(d["stride"]).astype(np.float32)
                self.layers_meta.append({
                    "idx": idx, "from": f, "type": "Detect",
                    "nc": int(d["nc"]),
                    "strides": strides,
                    "box_heads": box_heads,
                    "cls_heads": cls_heads,
                })
            else:
                raise ValueError(f"Unknown top-level module {cls}")

    def compile_all_ane(self, dump_hwx_dir: str | None = None):
        """Propagate shapes through the YOLO26n graph and compile all 102 active Convs to H16G HWX."""
        t0 = time.perf_counter()
        shapes: list[tuple[int, int]] = []  # (H, W) per layer output

        def compile_block(blk, h, w):
            bt = blk["type"]
            if bt == "Bottleneck":
                blk["cv1"].compile_for_ane(h, w)
                blk["cv2"].compile_for_ane(h, w)
            elif bt == "C3k":
                blk["cv1"].compile_for_ane(h, w)
                blk["cv2"].compile_for_ane(h, w)
                for sub in blk["m"]:
                    compile_block(sub, h, w)
                blk["cv3"].compile_for_ane(h, w)
            elif bt == "PSABlock":
                blk["qkv"].compile_for_ane(h, w)
                blk["pe"].compile_for_ane(h, w)
                blk["proj"].compile_for_ane(h, w)
                blk["ffn0"].compile_for_ane(h, w)
                blk["ffn1"].compile_for_ane(h, w)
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
                out_h, out_w = node["op"].compile_for_ane(in_h, in_w)
            elif nt == "C3k2":
                node["cv1"].compile_for_ane(in_h, in_w)
                for blk in node["m"]:
                    compile_block(blk, in_h, in_w)
                node["cv2"].compile_for_ane(in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "SPPF":
                node["cv1"].compile_for_ane(in_h, in_w)
                node["cv2"].compile_for_ane(in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "C2PSA":
                node["cv1"].compile_for_ane(in_h, in_w)
                for blk in node["m"]:
                    compile_block(blk, in_h, in_w)
                node["cv2"].compile_for_ane(in_h, in_w)
                out_h, out_w = in_h, in_w
            elif nt == "Upsample":
                out_h, out_w = in_h * 2, in_w * 2
            elif nt == "Concat":
                out_h, out_w = in_h, in_w
            elif nt == "Detect":
                for s_idx, src_idx in enumerate(f):
                    sh, sw = shapes[src_idx]
                    for op in node["box_heads"][s_idx]:
                        op.compile_for_ane(sh, sw)
                    for op in node["cls_heads"][s_idx]:
                        op.compile_for_ane(sh, sw)
                out_h, out_w = 0, 0
            shapes.append((out_h, out_w))

        elapsed_ms = (time.perf_counter() - t0) * 1e3
        total_hwx_bytes = sum(len(op.compiled.hwx) for op in self.convs.values() if op.compiled)
        if dump_hwx_dir:
            os.makedirs(dump_hwx_dir, exist_ok=True)
            for nm, op in list(self.convs.items())[:5]:
                with open(os.path.join(dump_hwx_dir, f"{nm}.hwx"), "wb") as fp:
                    fp.write(op.compiled.hwx)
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
            # Attention
            B, C, H, W = x.shape
            N = H * W
            nh, hd, kd, scale = blk["num_heads"], blk["head_dim"], blk["key_dim"], blk["scale"]
            qkv = self._run_conv(blk["qkv"], x, rt).astype(np.float32)
            qkv = qkv.reshape(B, nh, 2 * kd + hd, N)
            q = qkv[:, :, :kd, :]
            k = qkv[:, :, kd:2 * kd, :]
            v = qkv[:, :, 2 * kd:, :]
            # attn = softmax(((q * scale)^T @ k), dim=-1) -> [B, nh, N, N]
            scores = np.matmul((q * scale).transpose(0, 1, 3, 2), k)
            scores -= scores.max(axis=-1, keepdims=True)
            attn = np.exp(scores)
            attn /= attn.sum(axis=-1, keepdims=True)
            # x_attn = (v @ attn^T).reshape(B, C, H, W) + pe(v.reshape(B, C, H, W))
            v_img = v.reshape(B, C, H, W)
            pe_out = self._run_conv(blk["pe"], v_img, rt).astype(np.float32)
            att_out = np.matmul(v, attn.transpose(0, 1, 3, 2)).reshape(B, C, H, W) + pe_out
            proj_out = self._run_conv(blk["proj"], att_out, rt).astype(np.float32)
            x1 = x.astype(np.float32) + proj_out if blk["add"] else proj_out
            # FFN
            ffn_out = self._run_conv(blk["ffn1"], self._run_conv(blk["ffn0"], x1, rt), rt).astype(np.float32)
            x2 = x1 + ffn_out if blk["add"] else ffn_out
            return x2.astype(x.dtype)
        elif bt == "Sequential":
            y = x
            for item in blk["items"]:
                y = self._run_block(item, y, rt)
            return y
        raise ValueError(f"Unknown block {bt}")

    def forward(self, img_nchw: np.ndarray, rt: ANERuntime | None = None,
                max_det: int = 300) -> tuple[np.ndarray, dict[str, np.ndarray]]:
        """Run full YOLO26n forward pass (ANE if rt is provided, else FP32 CPU reference)."""
        dtype = np.float16 if rt is not None else np.float32
        x = img_nchw.astype(dtype, copy=False)
        outputs: list[np.ndarray] = []
        raw_heads: dict[str, np.ndarray] = {}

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
            elif nt == "Detect":
                # Native YOLO26 end-to-end NMS-free head (reg_max=1, no DFL!)
                box_list, cls_list, anchor_list, stride_list = [], [], [], []
                for s_idx, feat in enumerate(inp):
                    _, _, h, w = feat.shape
                    b = feat
                    for op in node["box_heads"][s_idx]:
                        b = self._run_conv(op, b, rt)
                    c_out = feat
                    for op in node["cls_heads"][s_idx]:
                        c_out = self._run_conv(op, c_out, rt)
                    b_f32 = b.astype(np.float32).reshape(1, 4, -1)
                    c_f32 = c_out.astype(np.float32).reshape(1, node["nc"], -1)
                    box_list.append(b_f32)
                    cls_list.append(c_f32)
                    # Anchors: grid centers (x+0.5, y+0.5)
                    sx = np.arange(w, dtype=np.float32) + 0.5
                    sy = np.arange(h, dtype=np.float32) + 0.5
                    gy, gx = np.meshgrid(sy, sx, indexing="ij")
                    anc = np.stack([gx.reshape(-1), gy.reshape(-1)], axis=0)  # [2, H*W]
                    anchor_list.append(anc)
                    stride_list.append(np.full((1, h * w), node["strides"][s_idx], dtype=np.float32))

                boxes_raw = np.concatenate(box_list, axis=2)    # [1, 4, 8400]
                scores_raw = np.concatenate(cls_list, axis=2)   # [1, 80, 8400]
                anchors = np.concatenate(anchor_list, axis=1)[None, :, :]  # [1, 2, 8400]
                strides = np.concatenate(stride_list, axis=1)[None, :, :]  # [1, 1, 8400]

                # dist2bbox (xyxy, end2end=True): x1y1 = anchor - lt, x2y2 = anchor + rb
                x1y1 = (anchors - boxes_raw[:, :2, :]) * strides
                x2y2 = (anchors + boxes_raw[:, 2:, :]) * strides
                dboxes = np.concatenate([x1y1, x2y2], axis=1)  # [1, 4, 8400]
                probs = 1.0 / (1.0 + np.exp(-np.clip(scores_raw, -40.0, 40.0)))  # [1, 80, 8400]
                raw_heads["boxes"] = dboxes
                raw_heads["probs"] = probs

                # End-to-end NMS-free top-k selection (exact match to Ultralytics Detect.postprocess!)
                boxes_n = dboxes[0].T   # [8400, 4]
                scores_n = probs[0].T   # [8400, 80]
                k = min(max_det, scores_n.shape[0])
                max_scores = scores_n.max(axis=1)
                ori_idx = np.argpartition(-max_scores, k - 1)[:k]
                ori_idx = ori_idx[np.argsort(-max_scores[ori_idx])]
                sub_scores = scores_n[ori_idx]  # [k, 80]
                flat = sub_scores.reshape(-1)
                top_flat = np.argpartition(-flat, k - 1)[:k]
                top_flat = top_flat[np.argsort(-flat[top_flat])]
                det_scores = flat[top_flat]
                det_cls = top_flat % node["nc"]
                det_anc = ori_idx[top_flat // node["nc"]]
                det_boxes = boxes_n[det_anc]
                dets = np.concatenate([det_boxes, det_scores[:, None], det_cls[:, None].astype(np.float32)], axis=1)
                out = dets
            outputs.append(out)
        return outputs[-1], raw_heads


# ---------------------------------------------------------------------------
# Letterbox Image Preprocessing & Hardware Stats
# ---------------------------------------------------------------------------
def letterbox_image(img_path: str, size: int = 640):
    img = Image.open(img_path).convert("RGB")
    orig_w, orig_h = img.size
    scale = min(size / orig_w, size / orig_h)
    new_w, new_h = int(round(orig_w * scale)), int(round(orig_h * scale))
    pad_w = (size - new_w) / 2.0
    pad_h = (size - new_h) / 2.0
    left, top = int(round(pad_w - 0.1)), int(round(pad_h - 0.1))
    resized = img.resize((new_w, new_h), Image.BILINEAR)
    canvas = Image.new("RGB", (size, size), (114, 114, 114))
    canvas.paste(resized, (left, top))
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    nchw = arr.transpose(2, 0, 1)[None, :, :, :].copy()
    return nchw, (orig_w, orig_h, scale, left, top)


def read_ane_stats() -> dict[str, int]:
    stats = {}
    path = "/sys/bus/platform/devices/484000000.ane/ane_stats"
    if os.path.exists(path):
        for line in open(path):
            parts = line.strip().split()
            if len(parts) == 2:
                stats[parts[0]] = int(parts[1])
    return stats


def unscale_box(box, meta):
    orig_w, orig_h, scale, left, top = meta
    x1 = max(0.0, min(orig_w, (box[0] - left) / scale))
    y1 = max(0.0, min(orig_h, (box[1] - top) / scale))
    x2 = max(0.0, min(orig_w, (box[2] - left) / scale))
    y2 = max(0.0, min(orig_h, (box[3] - top) / scale))
    return x1, y1, x2, y2


def main():
    ap = argparse.ArgumentParser(description="Run YOLO26n natively on Linux Apple M4 ANE (no CoreML)")
    ap.add_argument("--weights", default=str(_REPO_ROOT / "models" / "yolo26n.pt"))
    ap.add_argument("--image", default=str(_REPO_ROOT / "models" / "bus.jpg"))
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--verify-cpu", action="store_true", help="Also run FP32 CPU reference and compare")
    ap.add_argument("--runs", type=int, default=3, help="Number of warm ANE inference runs to benchmark")
    ap.add_argument("--dump-hwx", default=None, help="Optional directory to dump sample compiled HWX binaries")
    args = ap.parse_args()

    print(f"[1/4] Loading YOLO26n checkpoint (zero PyTorch): {args.weights}")
    engine = YOLO26nEngine(args.weights, img_size=640)
    print(f"      Parsed {len(engine.layers_meta)} layers, {len(engine.convs)} active Conv/DWConv ops, {len(engine.class_names)} COCO classes.")

    print("[2/4] Compiling all 102 active Conv/DWConv layers to native H16G Mach-O HWX binaries...")
    n_ops, hwx_bytes, compile_ms = engine.compile_all_ane(dump_hwx_dir=args.dump_hwx)
    print(f"      Compiled {n_ops} H16G HWX programs ({hwx_bytes / (1024*1024):.2f} MiB total) in {compile_ms:.1f} ms.")

    img_nchw, meta = letterbox_image(args.image, size=640)
    print(f"      Preprocessed {args.image} ({meta[0]}x{meta[1]}) -> [1, 3, 640, 640].")

    rt = ANERuntime("/dev/accel/accel0", max_resident=128)
    caps = rt.get_caps()
    print(f"[3/4] Connected to /dev/accel/accel0: ABI={caps['abi_version']}, chip_family=H{caps['chip_family']}")

    try:
        # Cold run (loads all 102 HWX programs into ANE driver & executes)
        st_before = read_ane_stats()
        t0 = time.perf_counter()
        dets_ane, raw_ane = engine.forward(img_nchw, rt=rt)
        t_cold = (time.perf_counter() - t0) * 1e3
        st_after_cold = read_ane_stats()
        print(f"      Cold ANE pass (load + exec): {t_cold:.1f} ms | resident={len(rt._resident)}/{n_ops} | loads={rt.total_loads} | execs={rt.total_execs}")

        # Warm benchmark runs
        warm_times = []
        hw_before = read_ane_stats()
        for r in range(args.runs):
            t0 = time.perf_counter()
            dets_ane, raw_ane = engine.forward(img_nchw, rt=rt)
            warm_times.append((time.perf_counter() - t0) * 1e3)
        hw_after = read_ane_stats()
        hw_jobs = hw_after.get("jobs", 0) - hw_before.get("jobs", 0)
        hw_busy_ms = (hw_after.get("busy_ns", 0) - hw_before.get("busy_ns", 0)) / 1e6
        print(f"[4/4] Warm ANE inference ({args.runs} runs): median={np.median(warm_times):.2f} ms, min={np.min(warm_times):.2f} ms")
        print(f"      Hardware counters (/sys/.../ane_stats): +{hw_jobs} ANE jobs ({hw_jobs // args.runs}/frame), HW busy={hw_busy_ms / args.runs:.2f} ms/frame")

        print(f"\n=== YOLO26n Detections on {os.path.basename(args.image)} (Linux M4 Max ANE, conf >= {args.conf}) ===")
        ane_kept = dets_ane[dets_ane[:, 4] >= args.conf]
        for i, row in enumerate(ane_kept):
            x1, y1, x2, y2 = unscale_box(row[:4], meta)
            cid = int(row[5])
            cname = engine.class_names.get(cid, str(cid))
            print(f"  [{i+1}] {cname:15s} conf={row[4]:.4f}  box=[{x1:6.1f}, {y1:6.1f}, {x2:6.1f}, {y2:6.1f}]")

        if args.verify_cpu:
            print("\n=== Running Independent FP32 CPU Reference for Verification ===")
            t0 = time.perf_counter()
            dets_cpu, raw_cpu = engine.forward(img_nchw, rt=None)
            t_cpu = (time.perf_counter() - t0) * 1e3
            print(f"      CPU FP32 reference finished in {t_cpu:.1f} ms")
            cpu_kept = dets_cpu[dets_cpu[:, 4] >= args.conf]
            for i, row in enumerate(cpu_kept):
                x1, y1, x2, y2 = unscale_box(row[:4], meta)
                cid = int(row[5])
                cname = engine.class_names.get(cid, str(cid))
                print(f"  [{i+1}] {cname:15s} conf={row[4]:.4f}  box=[{x1:6.1f}, {y1:6.1f}, {x2:6.1f}, {y2:6.1f}]")
            prob_diff = float(np.max(np.abs(raw_ane["probs"] - raw_cpu["probs"])))
            prob_mean = float(np.mean(np.abs(raw_ane["probs"] - raw_cpu["probs"])))
            print(f"\n=== ANE FP16 vs CPU FP32 Agreement ===")
            print(f"      Detections (conf>={args.conf}): ANE={len(ane_kept)}, CPU={len(cpu_kept)}")
            print(f"      8400x80 class prob tensor: mean_abs_err={prob_mean:.6f}, max_abs_err={prob_diff:.6f}")
    finally:
        rt.close()


if __name__ == "__main__":
    main()
