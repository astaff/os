#!/usr/bin/env python3
"""
H16 (Apple M4 / M4 Pro / M4 Max) Neural Engine Compiler & Linux ABI-3 Runtime.

Directly emits H16G Mach-O HWX objects (magic 0xBEEFFACE, cpusubtype=7) and
executes them natively on Linux via /dev/accel/accel0 (ane_t6021 ABI 3)
without CoreML, macOS, or Apple's proprietary compiler.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import glob
import mmap
import os
import struct
import sys
from collections import OrderedDict
from dataclasses import dataclass

try:
    import numpy as np
except ImportError:
    _pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
    for p in sorted(glob.glob(f"/nix/store/*-python{_pyver}-numpy-*/lib/python{_pyver}/site-packages"), reverse=True):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    import numpy as np

# ---------------------------------------------------------------------------
# Linux /dev/accel/accel0 ABI 3 ioctl numbers (recovered from ane_t6021.ko)
# ---------------------------------------------------------------------------
DRM_IOCTL_ANE_GET_CAPS = 0xC0206440       # struct drm_ane_get_caps (32 B)
DRM_IOCTL_ANE_H16_LOAD = 0xC0586447       # struct drm_ane_h16_load (88 B)
DRM_IOCTL_ANE_H16_EXEC = 0x40106448       # struct drm_ane_h16_exec (16 B)
DRM_IOCTL_ANE_H16_EXPORT_DMABUF = 0xC0106449
DRM_IOCTL_ANE_H16_EXEC_SYNC = 0xC018644A

# ---------------------------------------------------------------------------
# Hardware 128-byte FP16 Piecewise-Linear LUTs (KDMA activation LUT 0x1584..86)
# ---------------------------------------------------------------------------
SILU_LUT_WORDS = (
    0x7C00C91A, 0x7C000000, 0x9C5E98CD, 0xA0EF9E65, 0xA5A9A37B, 0xAA45A83B,
    0xAE85AC8E, 0xB210B088, 0xB470B3A9, 0xB284B460, 0x34BE96FB, 0x3CE439D0,
    0x409F3F0B, 0x42CC41B7, 0x447343DC, 0x457A44F8, 0x467E45FC, 0x477F46FE,
    0x945D47FF, 0x3C00A191, 0x00019C00, 0x00000001, 0x00000000, 0x00000000,
    0x00000000, 0x00000000, 0x00000000, 0x00000000, 0x00000000, 0x00000000,
    0x00000000, 0x00000000,
)
SIGMOID_LUT_WORDS = (
    0x4829C8F8, 0x3C000000, 0x10870D7F, 0x16261377, 0x1C2B1910, 0x21A01EDA,
    0x2781249B, 0x2CDB2A12, 0x31D62FA1, 0x360A344E, 0x38FB3800, 0x3A8A39D9,
    0x3B653B0C, 0x3BC43B9F, 0x3BE93BDB, 0x3BF83BF2, 0x3BFD3BFB, 0x3BFF3BFE,
    0x09AC3BFF, 0x163E170C, 0x00013BE6, 0x00000001, 0x00000000, 0x00000000,
    0x00000000, 0x00000000, 0x00000000, 0x00000000, 0x00000000, 0x00000000,
    0x00000000, 0x00000000,
)
SILU_LUT_BYTES = struct.pack("<32I", *SILU_LUT_WORDS)
SIGMOID_LUT_BYTES = struct.pack("<32I", *SIGMOID_LUT_WORDS)


def align_up(v: int, a: int) -> int:
    return (v + a - 1) // a * a


def surface_layout(n: int, c: int, h: int, w: int) -> tuple[int, int, int, int]:
    """Compute ANE physical surface layout (64-byte row stride alignment)."""
    row = align_up(w * 2, 64)
    plane = h * row
    batch = c * plane
    total = n * batch
    return row, plane, batch, total


def ocg_chunks(cout: int, max_lanes: int = 16) -> list[int]:
    """Decompose Cout/16 into descending powers of 2 <= max_lanes."""
    assert cout > 0 and cout % 16 == 0, f"Cout={cout} must be a positive multiple of 16"
    rem = cout // 16
    chunks = []
    p = max_lanes
    while rem > 0:
        if rem >= p:
            chunks.append(p)
            rem -= p
        else:
            p //= 2
    return chunks


def pack_dense_conv_weights(W_oihw: np.ndarray, bias: np.ndarray | None = None,
                            max_lanes: int = 16) -> tuple[bytes, int]:
    """
    Pack FP16 dense Conv2d weights [Cout, Cin, Kh, Kw] (+ optional [Cout] bias)
    into 16 64-byte-aligned KDMA packets with power-of-2 OCG lane chunking.
    """
    cout, cin, kh, kw = W_oihw.shape
    taps = kh * kw
    W_flat = np.ascontiguousarray(W_oihw, dtype=np.float16).reshape(cout, cin, taps)
    B_f16 = np.ascontiguousarray(bias, dtype=np.float16) if bias is not None else None
    chunks = ocg_chunks(cout, max_lanes=max_lanes)

    # Fast vectorized packing per chunk across all 16 packets
    pkt_parts: list[list[bytes]] = [[] for _ in range(16)]
    ch_base = 0
    for lanes in chunks:
        # Slice [16, lanes, cin, taps] -> [16, cin, taps, lanes]
        w_blk = W_flat[ch_base:ch_base + 16 * lanes].reshape(16, lanes, cin, taps).transpose(0, 2, 3, 1)
        w_blk = np.ascontiguousarray(w_blk)
        b_blk = B_f16[ch_base:ch_base + 16 * lanes].reshape(16, lanes) if B_f16 is not None else None
        for p in range(16):
            if b_blk is not None:
                pkt_parts[p].append(b_blk[p].tobytes())
            pkt_parts[p].append(w_blk[p].tobytes())
        ch_base += 16 * lanes

    raw_pkt_len = sum(len(x) for x in pkt_parts[0])
    pkt_stride = align_up(raw_pkt_len, 64)
    pad = b"\0" * (pkt_stride - raw_pkt_len)
    packed = b"".join(b"".join(parts) + pad for parts in pkt_parts)
    return packed, pkt_stride


def pack_dw3x3_weights(W_c133: np.ndarray, bias: np.ndarray | None = None) -> tuple[bytes, int]:
    """
    Pack FP16 Depthwise 3x3 Conv weights [C, 1, 3, 3] (+ optional [C] bias)
    into 16 64-byte-aligned KDMA packets.
    Packet p holds channels p, p+16, p+32, ..., each as [optional bias, 9 taps].
    """
    c = W_c133.shape[0]
    assert c > 0 and c % 16 == 0, f"DWConv C={c} must be a positive multiple of 16"
    ch_per_pkt = c // 16
    W_flat = np.ascontiguousarray(W_c133, dtype=np.float16).reshape(c, 9)
    B_f16 = np.ascontiguousarray(bias, dtype=np.float16) if bias is not None else None
    pkts = []
    for p in range(16):
        buf = bytearray()
        for lane in range(ch_per_pkt):
            ch = p + lane * 16
            if B_f16 is not None:
                buf.extend(B_f16[ch:ch + 1].tobytes())
            buf.extend(W_flat[ch].tobytes())
        stride = align_up(len(buf), 64)
        buf.extend(b"\0" * (stride - len(buf)))
        pkts.append(bytes(buf))
    return b"".join(pkts), len(pkts[0])


# ---------------------------------------------------------------------------
# Mach-O HWX Container (0xBEEFFACE, cputype=0x80, cpusubtype=7 H16G) Builder
# ---------------------------------------------------------------------------
def _section_64(sectname: str, segname: str, addr: int, size: int, offset: int,
                align: int, flags: int, reloff: int = 0, nreloc: int = 0) -> bytes:
    return struct.pack(
        "<16s16sQQIIIIIIII",
        sectname.encode().ljust(16, b"\0")[:16],
        segname.encode().ljust(16, b"\0")[:16],
        addr, size, offset, align, reloff, nreloc, flags, 0, 0, 0,
    )


def _segment_64(segname: str, vmaddr: int, vmsize: int, fileoff: int, filesize: int,
                maxprot: int, initprot: int, flags: int, sections: list[bytes]) -> bytes:
    cmdsize = 72 + sum(len(s) for s in sections)
    hdr = struct.pack(
        "<II16sQQQQiiii",
        0x19, cmdsize, segname.encode().ljust(16, b"\0")[:16],
        vmaddr, vmsize, fileoff, filesize, maxprot, initprot, len(sections), flags,
    )
    return hdr + b"".join(sections)


def build_hwx_and_sections(
    td: bytes,
    kern: bytes,
    bindings: list[dict],
    kernel_relocs: list[int],
    format_code: int = 0x04,
    record_count: int = 16,
) -> tuple[bytes, tuple[bytes, bytes, bytes, bytes]]:
    """Build complete H16G Mach-O HWX image + 4 Linux ABI-3 auxiliary sections."""
    has_kernel = len(kern) > 0
    next_vm = 0x30000000
    binding_vms, binding_sizes = [], []
    for b in bindings:
        sz = align_up(b["storage_bytes"], 0x4000)
        binding_vms.append(next_vm)
        binding_sizes.append(sz)
        next_vm += sz

    text_vm = next_vm
    text_const_vm = align_up(text_vm + len(td), 0x40)
    text_file_off = 0x4000 if (len(kernel_relocs) <= 1 and len(bindings) <= 2) else 0x8000
    text_seg_size = 0x8000
    kernel_vm = text_vm + text_seg_size if has_kernel else 0
    kernel_file_off = text_file_off + text_seg_size
    kernel_seg_size = align_up(len(kern), 0x4000) if has_kernel else 0
    text_const_file = align_up(text_file_off + len(td), 0x40)

    commands = [_segment_64("__PAGEZERO", 0, 0x4000, 0, 0, 0, 0, 4, [])]
    for b, vm, sz in zip(bindings, binding_vms, binding_sizes):
        is_in = b["is_input"]
        sec = _section_64("__const" if is_in else "__data", "__FVMLIB", vm, sz, 0, 14, 0x21 if is_in else 0x23)
        prot = 1 if is_in else 2
        commands.append(_segment_64("__FVMLIB", vm, sz, 0, 0, prot, prot, 6, [sec]))

    text_cmd_idx = len(commands)
    text_flags = 0x28 if not kernel_relocs else 0x128
    text_sec0 = _section_64("__text", "__TEXT", text_vm, len(td), text_file_off, 14, text_flags)
    text_sec1 = _section_64("__const", "__TEXT", text_const_vm, 0x4000, text_const_file, 6, 0x26)
    commands.append(_segment_64("__TEXT", text_vm, text_seg_size, text_file_off, text_seg_size, 5, 5, 0, [text_sec0, text_sec1]))

    if has_kernel:
        ksec = _section_64("__kern_0", "__KERN_0", kernel_vm, len(kern), kernel_file_off, 6, 0x26)
        commands.append(_segment_64("__KERN_0", kernel_vm, kernel_seg_size, kernel_file_off, kernel_seg_size, 1, 1, 4, [ksec]))

    for b, vm in zip(bindings, binding_vms):
        br = bytearray(0x20)
        struct.pack_into("<IIQQ", br, 0, 0x40, 0x20, 0x18, vm)
        nm = b["short_name"].encode()[:8]
        br[0x18:0x18 + len(nm)] = nm
        commands.append(bytes(br))

    res_addrs = list(binding_vms) + ([kernel_vm] if has_kernel else [])
    pd = bytearray(0x8A0)
    struct.pack_into("<IIII", pd, 0, 4, 0x8A0, 4, 0x222)
    struct.pack_into("<Q", pd, 0x10, text_vm)
    struct.pack_into("<Q", pd, 0x20, text_const_vm)
    for idx, addr in enumerate(res_addrs[:5]):
        struct.pack_into("<Q", pd, 0x70 + idx * 0x10, addr)
    struct.pack_into("<Q", pd, 0x810, text_vm)
    struct.pack_into("<II", pd, 0x820, 4, len(td) // 4)
    struct.pack_into("<I", pd, 0x830, 1)
    struct.pack_into("<II", pd, 0x838, 0xFFFFFFFF, 0xFFFFFFFF)
    struct.pack_into("<II", pd, 0x844, 0xFFFF, 0x898)
    struct.pack_into("<I", pd, 0x860, record_count)
    struct.pack_into("<I", pd, 0x868, 4)
    struct.pack_into("<I", pd, 0x870, 2)
    struct.pack_into("<III", pd, 0x878, 7, 8, 0x461C4000)
    struct.pack_into("<III", pd, 0x888, 9, 8, format_code)
    pd[0x898:0x89C] = b"main"
    commands.append(bytes(pd))

    def make_tensor_desc(b: dict, bind_idx: int) -> bytes:
        n, c, h, w = b["shape"]
        row, plane, batch, total = b["row"], b["plane"], b["batch"], b["storage_bytes"]
        sym = b["symbol"].encode()
        short = b["short_name"].encode()
        sym_off = 0xD3D
        short_off = sym_off + len(sym) + 1
        rec_bytes = max(0xD48, align_up(short_off + len(short) + 1, 8))
        d = bytearray(rec_bytes)
        struct.pack_into("<IIII", d, 0, 4, rec_bytes, 3, 0x34A)
        struct.pack_into("<IIIII", d, 0x10, 3, bind_idx, 0xD38, 0, sym_off)
        struct.pack_into("<IIIIII", d, 0x24, 5, n, c, h, w, 1)
        struct.pack_into("<QQQQQ", d, 0x50, batch, plane, row, 2, total)
        struct.pack_into("<IIQ", d, 0x78, 1, short_off, total)
        d[0xD38:0xD3C] = b"main"
        d[sym_off:sym_off + len(sym)] = sym
        d[short_off:short_off + len(short)] = short
        return bytes(d)

    for b in bindings:
        if b["is_input"]:
            commands.append(make_tensor_desc(b, 1))
    for b in bindings:
        if not b["is_input"]:
            commands.append(make_tensor_desc(b, 2))

    meta_txt = b"ANEC v1\nh16_ane_yolo26 v1\n\n Module ANEC:\n\t Target: h16g\n"
    meta_len = align_up(8 + len(meta_txt) + 1, 8)
    meta = bytearray(meta_len)
    struct.pack_into("<II", meta, 0, 8, meta_len)
    meta[8:8 + len(meta_txt)] = meta_txt
    commands.append(bytes(meta))

    symbols = bytearray()
    strings = bytearray(b"\0")

    def add_sym(name: str, ntype: int, nsect: int, ndesc: int, nval: int):
        strx = len(strings)
        strings.extend(name.encode() + b"\0")
        symbols.extend(struct.pack("<IBBHQ", strx, ntype, nsect, ndesc, nval))

    for i, (b, vm) in enumerate(zip(bindings, binding_vms)):
        add_sym(b["short_name"], 0x0F, 1 + i, 0, vm)
    kernel_section = len(bindings) + 3
    if has_kernel:
        seen_addends = [0]
        for r in kernel_relocs:
            addend = struct.unpack_from("<I", td, r)[0]
            if addend not in seen_addends:
                seen_addends.append(addend)
        for ti, addend in enumerate(seen_addends):
            add_sym(f"__kern_0_tile_{ti}", 0x0F, kernel_section, 2 if ti == 0 else 0, kernel_vm + addend)

    symtab_size = 24
    cmd_bytes = sum(len(c) for c in commands) + symtab_size
    cmd_end = 32 + cmd_bytes
    sym_off = align_up(cmd_end, 8)
    str_off = sym_off + len(symbols)
    rel_off = align_up(str_off + len(strings), 8)
    commands.append(struct.pack("<IIIIII", 0x02, symtab_size, sym_off, len(symbols) // 16, str_off, len(strings)))

    text_sec0 = _section_64("__text", "__TEXT", text_vm, len(td), text_file_off, 14, text_flags, rel_off if kernel_relocs else 0, len(kernel_relocs))
    commands[text_cmd_idx] = _segment_64("__TEXT", text_vm, text_seg_size, text_file_off, text_seg_size, 5, 5, 0, [text_sec0, text_sec1])

    img_len = (kernel_file_off + kernel_seg_size) if has_kernel else (text_file_off + text_seg_size)
    img = bytearray(img_len)
    struct.pack_into("<IIIIIIII", img, 0, 0xBEEFFACE, 0x80, 7, 2, len(commands), cmd_bytes, 0x00200000, 0)
    off = 32
    for c in commands:
        img[off:off + len(c)] = c
        off += len(c)
    img[sym_off:sym_off + len(symbols)] = symbols
    img[str_off:str_off + len(strings)] = strings
    for i, r in enumerate(kernel_relocs):
        struct.pack_into("<II", img, rel_off + i * 8, r, 0x07000000 | kernel_section)
    img[text_file_off:text_file_off + len(td)] = td
    if has_kernel:
        img[kernel_file_off:kernel_file_off + len(kern)] = kern

    # Auxiliary sections (GENERIC, OPERATION, PROCEDURE, TEXT_PROPERTIES)
    gen = bytearray(0x208 + 0x30 * len(bindings))
    struct.pack_into("<II", gen, 0, 1, 0x10)
    struct.pack_into("<I", gen, 0x204, len(bindings))
    for k, b in enumerate(bindings):
        e = 0x208 + 0x30 * k
        is_in = b["is_input"]
        struct.pack_into("<I", gen, e + 0x00, 1)
        struct.pack_into("<I", gen, e + 0x04, b["buf_id"])
        struct.pack_into("<I", gen, e + 0x08, 0 if is_in else 1)
        struct.pack_into("<I", gen, e + 0x10, 1 if is_in else 2)
        struct.pack_into("<Q", gen, e + 0x20, b["storage_bytes"])
        struct.pack_into("<I", gen, e + 0x28, 0xFFFF)

    refs = [(6 + idx, b["buf_id"]) for idx, b in enumerate(bindings)]
    if has_kernel:
        refs.append((6 + len(bindings), 0x3EF))
    oper = bytearray(4 + 0x40C)
    struct.pack_into("<I", oper, 0, 1)
    struct.pack_into("<I", oper, 4 + 0x08, len(refs))
    for j, (slot, tag) in enumerate(refs):
        struct.pack_into("<II", oper, 4 + 0x0C + 8 * j, slot, tag)

    proc = bytearray(0x38)
    struct.pack_into("<QQQIIQIIII", proc, 0, 1, 0x18, 0x20, 1, 3, 0, 1, 0, 0xFFFFFFFF, 4)

    tdp = bytearray(0x28)
    struct.pack_into("<I", tdp, 0x00, 1)
    struct.pack_into("<I", tdp, 0x0C, 1)
    struct.pack_into("<Q", tdp, 0x20, len(td))

    return bytes(img), (bytes(gen), bytes(oper), bytes(proc), bytes(tdp))


# ---------------------------------------------------------------------------
# H16 Task Descriptor Compilers (Conv1x1, Conv3x3, DWConv3x3, ALU, LUT)
# ---------------------------------------------------------------------------
@dataclass
class CompiledHWX:
    name: str
    hwx: bytes
    sections: tuple[bytes, bytes, bytes, bytes]
    in_shape: tuple[int, int, int, int]    # (1, Cin, H, W)
    out_shape: tuple[int, int, int, int]   # (1, Cout_padded, H, W)
    out_channels_logical: int              # Actual Cout (<= Cout_padded)
    in_row_elems: int
    out_row_elems: int


def compile_conv2d(
    name: str,
    W_oihw: np.ndarray,
    bias: np.ndarray | None,
    h: int,
    w: int,
    silu: bool = False,
    relu: bool = False,
) -> CompiledHWX:
    """Compile dense Conv2d (1x1 or 3x3 stride=1 pad=1) + fused Bias + fused SiLU/ReLU."""
    cout_orig, cin, kh, kw = W_oihw.shape
    assert kh == kw and kh in (1, 3), f"Unsupported kernel {kh}x{kw}"
    cout = align_up(cout_orig, 16)
    if cout != cout_orig:
        W_pad = np.zeros((cout, cin, kh, kw), dtype=np.float16)
        W_pad[:cout_orig] = W_oihw.astype(np.float16)
        if bias is not None:
            B_pad = np.zeros((cout,), dtype=np.float16)
            B_pad[:cout_orig] = bias.astype(np.float16)
        else:
            B_pad = None
    else:
        W_pad = W_oihw.astype(np.float16)
        B_pad = bias.astype(np.float16) if bias is not None else None

    row, plane, batch_in, storage_in = surface_layout(1, cin, h, w)
    _, _, batch_out, storage_out = surface_layout(1, cout, h, w)

    kern, step = pack_dense_conv_weights(W_pad, B_pad, max_lanes=16)
    stride_a = cin * row
    # For k=3 (pad=1), keep full image height in L2 SRAM (up to 4 MiB) so no ring-halo artifacts occur;
    # for k=1, 1 MiB strip budget is always exact.
    sram_budget = 0x400000 if kh == 3 else 0x100000
    bank_rows = min(h, max(1, sram_budget // stride_a))
    input_bytes = bank_rows * stride_a
    tile_mode = 0x200000
    tile_groups = 4 if cout >= 128 else (2 if cout >= 64 else 0)

    words = [0x00000001, 0, 0, 0, 0, 0x00000004, 0x04000068, 0, 0x00FFF868, 0, 0, 0, 0x00050009]
    words += [0xFFC01540, 0x000102C0] + [0x21] * 9
    words += [0x00031551] + [0x21] * 7
    words += [0x000F1559] + [(i + 1) * step for i in range(15)] + [step] * 16
    if silu:
        words += [0x00009584, 0x00000021, 0x00000080]
    words += [0x00010001, w, h, cin]

    smask = 0x2283
    svals = [w, h, cout]
    if kh == 3:
        smask |= 0x0010
        svals.append(0x5042A0C3)
    svals.append(bank_rows)
    svals.append(tile_mode)
    if tile_groups:
        smask |= 0x0400
        svals.append(tile_groups)
    svals.append(0x00100000)
    words.append(0x80000000 | (smask << 15) | 0x0005)
    words.extend(svals)

    words += [0x800C1342, 0x000000CE, row, plane, 0x0000135A, 0x01002031]
    words += [0x00009041, 0x00500172, 0x00500130]
    words += [0x98039045, row, stride_a, stride_a, stride_a, 0x0050017A, input_bytes]
    ne_word = 0x00103C00 | (0x00020000 if silu else (0x00010000 if relu else 0)) | (0x10 if B_pad is not None else 0)
    words += [0x80021241, ne_word, 0x00003C00]
    words += [0x81009444, row, plane, 0x01302031]
    words += [0x83109640, 0x00000012, 0x00A000A0, 0, 0x007F0000, 0x20010701]

    words.append(0x24009544)
    krel_w = len(words) * 4
    words += [0, 0]
    krelocs = [krel_w]
    if silu:
        lut_off = align_up(len(kern), 64)
        kern = kern.ljust(lut_off, b"\0") + SILU_LUT_BYTES
        words.append(0x24009586)
        krelocs.append(len(words) * 4)
        words += [lut_off, 0]
    words += [0x23009344, 0, 0, 0x23809442, 0, 0, 0x22001340, 0x00000021, 0x22001440, 0x01000031]
    words[4] = ((len(words) - 4) << 16)
    td = struct.pack(f"<{len(words)}I", *words)

    bindings = [
        {"short_name": "i0", "symbol": "x", "is_input": True, "shape": (1, cin, h, w),
         "row": row, "plane": plane, "batch": batch_in, "storage_bytes": storage_in, "buf_id": 4},
        {"short_name": "o0", "symbol": "y@output", "is_input": False, "shape": (1, cout, h, w),
         "row": row, "plane": plane, "batch": batch_out, "storage_bytes": storage_out, "buf_id": 5},
    ]
    hwx, secs = build_hwx_and_sections(td, kern, bindings, krelocs, format_code=0x04)
    return CompiledHWX(name, hwx, secs, (1, cin, h, w), (1, cout, h, w), cout_orig, row // 2, row // 2)


def compile_dwconv3x3(
    name: str,
    W_c133: np.ndarray,
    bias: np.ndarray | None,
    h: int,
    w: int,
    silu: bool = False,
) -> CompiledHWX:
    """Compile Depthwise 3x3 Conv2d (stride=1, pad=1) + fused Bias + fused SiLU."""
    c_orig = W_c133.shape[0]
    c = align_up(c_orig, 16)
    if c != c_orig:
        W_pad = np.zeros((c, 1, 3, 3), dtype=np.float16)
        W_pad[:c_orig] = W_c133.astype(np.float16)
        B_pad = np.zeros((c,), dtype=np.float16) if bias is not None else None
        if B_pad is not None:
            B_pad[:c_orig] = bias.astype(np.float16)
    else:
        W_pad = W_c133.astype(np.float16)
        B_pad = bias.astype(np.float16) if bias is not None else None

    row, plane, batch, storage = surface_layout(1, c, h, w)
    kern, step = pack_dw3x3_weights(W_pad, B_pad)
    stride_a = c * row
    bank_rows = min(h, max(1, 0x400000 // stride_a))
    input_bytes = bank_rows * stride_a

    words = [0x00000001, 0, 0, 0, 0, 0x0000000F, 0x04000068, 0, 0x00FFF868, 0, 0, 0, 0x00050009]
    words += [0xFFC01540, 0x000102C0] + [0x21] * 9
    words += [0x00031551] + [0x21] * 7
    words += [0x000F1559] + [(i + 1) * step for i in range(15)] + [step] * 16
    if silu:
        words += [0x00009584, 0x00000021, 0x00000080]
    words += [0x00010001, w, h, c]
    words += [0x93698005, w, h, c, 0x5042A0C3, 0x00014000, bank_rows, 0x210000, 0, 0x00100000]
    words += [0x800C1342, 0x000000CE, row, plane, 0x0000135A, 0x01002031]
    words += [0x00009041, 0x00500172, 0x00500130]
    words += [0x98039045, row, stride_a, stride_a, stride_a, 0x0050017A, input_bytes]
    ne_word = 0x00103C00 | (0x00020000 if silu else 0) | (0x10 if B_pad is not None else 0)
    words += [0x80021241, ne_word, 0x00003C00]
    words += [0x81009444, row, plane, 0x01302031]
    words += [0x83109640, 0x00000012, 0x00A000A0, 0, 0x007F0000, 0x20010701]

    words.append(0x24009544)
    krel_w = len(words) * 4
    words += [0, 0]
    krelocs = [krel_w]
    if silu:
        lut_off = align_up(len(kern), 64)
        kern = kern.ljust(lut_off, b"\0") + SILU_LUT_BYTES
        words.append(0x24009586)
        krelocs.append(len(words) * 4)
        words += [lut_off, 0]
    words += [0x23009344, 0, 0, 0x23809442, 0, 0, 0x22001340, 0x00000021, 0x22001440, 0x01000031]
    words[4] = ((len(words) - 4) << 16)
    td = struct.pack(f"<{len(words)}I", *words)

    bindings = [
        {"short_name": "i0", "symbol": "x", "is_input": True, "shape": (1, c, h, w),
         "row": row, "plane": plane, "batch": batch, "storage_bytes": storage, "buf_id": 4},
        {"short_name": "o0", "symbol": "y@output", "is_input": False, "shape": (1, c, h, w),
         "row": row, "plane": plane, "batch": batch, "storage_bytes": storage, "buf_id": 5},
    ]
    hwx, secs = build_hwx_and_sections(td, kern, bindings, krelocs, format_code=0x0F)
    return CompiledHWX(name, hwx, secs, (1, c, h, w), (1, c, h, w), c_orig, row // 2, row // 2)


# ---------------------------------------------------------------------------
# Live /dev/accel/accel0 Loaded Program + Automatic LRU Session Manager
# ---------------------------------------------------------------------------
class LoadedANEProgram:
    """A single HWX program loaded into an open /dev/accel/accel0 file descriptor."""

    def __init__(self, compiled: CompiledHWX, dev_path: str = "/dev/accel/accel0"):
        self.compiled = compiled
        self.fd = os.open(dev_path, os.O_RDWR)
        try:
            hwx_buf = (ctypes.c_ubyte * len(compiled.hwx)).from_buffer_copy(compiled.hwx)
            sec_bufs = [(ctypes.c_ubyte * len(s)).from_buffer_copy(s) for s in compiled.sections]
            secs_arr = bytearray(64)
            for idx, sb in enumerate(sec_bufs):
                struct.pack_into("<IIQ", secs_arr, idx * 16, idx + 1, len(sb), ctypes.addressof(sb))
            secs_c = (ctypes.c_ubyte * 64).from_buffer(secs_arr)
            la = bytearray(88)
            struct.pack_into("<QQQII", la, 0, ctypes.addressof(hwx_buf), len(compiled.hwx), ctypes.addressof(secs_c), 4, 0)
            fcntl.ioctl(self.fd, DRM_IOCTL_ANE_H16_LOAD, la)
            self.surf_cnt = struct.unpack_from("<I", la, 32)[0]
            self.surf_sizes = struct.unpack_from("<4Q", la, 40)[:self.surf_cnt]
            self.surf_dirs = struct.unpack_from("<4I", la, 72)[:self.surf_cnt]
            self.mms = [mmap.mmap(-1, sz) for sz in self.surf_sizes]
            self.in_idx = self.surf_dirs.index(1)
            self.out_idx = self.surf_dirs.index(2)
            # Pre-build exec ioctl buffer descriptor array
            self._ba = bytearray(self.surf_cnt * 16)
            self._ptrs = []
            for idx, (mm, sz) in enumerate(zip(self.mms, self.surf_sizes)):
                c_ref = ctypes.c_char.from_buffer(mm)
                self._ptrs.append(c_ref)
                struct.pack_into("<QQ", self._ba, idx * 16, ctypes.addressof(c_ref), sz)
            self._bc = (ctypes.c_ubyte * len(self._ba)).from_buffer(self._ba)
            self._ea = bytearray(16)
            struct.pack_into("<QII", self._ea, 0, ctypes.addressof(self._bc), self.surf_cnt, 0)
            # Zero-copy numpy views over the mmap'd ANE buffers!
            _, cin, h, _ = compiled.in_shape
            _, cout, ho, _ = compiled.out_shape
            self.in_view = np.frombuffer(self.mms[self.in_idx], dtype=np.float16,
                                         count=cin * h * compiled.in_row_elems).reshape(1, cin, h, compiled.in_row_elems)
            self.out_view = np.frombuffer(self.mms[self.out_idx], dtype=np.float16,
                                          count=cout * ho * compiled.out_row_elems).reshape(1, cout, ho, compiled.out_row_elems)
        except Exception:
            os.close(self.fd)
            raise

    def run(self, x_nchw: np.ndarray) -> np.ndarray:
        _, cin, h, w = self.compiled.in_shape
        if self.compiled.in_row_elems == w:
            np.copyto(self.in_view, x_nchw, casting="unsafe")
        else:
            self.in_view[:, :, :, :w] = x_nchw
            self.in_view[:, :, :, w:] = 0
        fcntl.ioctl(self.fd, DRM_IOCTL_ANE_H16_EXEC, self._ea)
        co = self.compiled.out_channels_logical
        _, _, ho, wo = self.compiled.out_shape
        return np.array(self.out_view[:, :co, :, :wo], copy=True)

    def close(self):
        if self.fd >= 0:
            self.in_view = None
            self.out_view = None
            self._ptrs = []
            for mm in self.mms:
                mm.close()
            self.mms = []
            os.close(self.fd)
            self.fd = -1


class ANERuntime:
    """Manages compiled H16 programs with automatic resident caching / LRU eviction."""

    def __init__(self, dev_path: str = "/dev/accel/accel0", max_resident: int = 128):
        self.dev_path = dev_path
        self.max_resident = max_resident
        self._resident: OrderedDict[str, LoadedANEProgram] = OrderedDict()
        self.total_loads = 0
        self.total_execs = 0

    def get_caps(self) -> dict:
        fd = os.open(self.dev_path, os.O_RDWR)
        try:
            buf = bytearray(32)
            fcntl.ioctl(fd, DRM_IOCTL_ANE_GET_CAPS, buf)
            flags, size, abi, chip, sec_sz, bind_sz, exec_sz, pad = struct.unpack("<8I", buf)
            return {"abi_version": abi, "chip_family": chip, "sec_size": sec_sz, "exec_io_size": exec_sz}
        finally:
            os.close(fd)

    def _evict_one(self):
        if self._resident:
            _, prog = self._resident.popitem(last=False)
            prog.close()

    def load(self, compiled: CompiledHWX) -> LoadedANEProgram:
        if compiled.name in self._resident:
            self._resident.move_to_end(compiled.name)
            return self._resident[compiled.name]
        while len(self._resident) >= self.max_resident:
            self._evict_one()
        while True:
            try:
                prog = LoadedANEProgram(compiled, self.dev_path)
                break
            except OSError as e:
                if e.errno in (errno.ENOSPC, errno.ENOMEM, errno.EBUSY, errno.EMFILE) and self._resident:
                    self._evict_one()
                    self.max_resident = min(self.max_resident, len(self._resident) + 1)
                else:
                    raise
        self._resident[compiled.name] = prog
        self.total_loads += 1
        return prog

    def execute(self, compiled: CompiledHWX, x_nchw: np.ndarray) -> np.ndarray:
        prog = self.load(compiled)
        self.total_execs += 1
        return prog.run(x_nchw)

    def close(self):
        while self._resident:
            self._evict_one()
