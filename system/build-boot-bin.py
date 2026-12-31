#!/usr/bin/env python3
"""Assemble and verify Stage 2 boot.bin for J616c (T6041 / 27.2.1).

Layout (zero padding between FDT, Image.gz, and optional aura_initramfs):
  aura_stage2.bin
  | chosen.bootargs=<...><spaces>\n (8-byte aligned)
  | t6041-j616c.dtb
  | Image.gz
  [| b"aura_initramfs" + u32_le(len(initrd)) + initrd]
"""
import argparse
import gzip
import json
import struct
import zlib
from pathlib import Path

DCP_UUID_26B131 = b"71F140DC-F18D-31B3-9772-537A5CC8400D"
GPU_MARKERS = (b"apple,agx-t6041", b"FDT: GPU: T6041")
FDT_MAGIC = b"\xd0\x0d\xfe\xed"
ARM64_KERNEL_MAGIC = b"ARM\x64"
GZIP_MAGIC = b"\x1f\x8b\x08"
INITRAMFS_MAGIC = b"aura_initramfs"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
INSTALLER_ARGS = ["root=LABEL=os", "rd.fstab=no", "rootfstype=ext4", "rootflags=noatime"]


def locate_fdt(data: bytes) -> tuple[int, int]:
    pos = 0
    while True:
        off = data.find(FDT_MAGIC, pos)
        if off < 0:
            raise AssertionError("FDT magic (d00dfeed) not found in boot.bin")
        if off % 4 == 0 and off + 40 <= len(data):
            totalsize, off_dt_struct, _, _, version = struct.unpack_from(">IIIII", data, off + 4)
            if 40 <= off_dt_struct < totalsize and 16 <= version <= 17 and off + totalsize <= len(data):
                return off, totalsize
        pos = off + 1


def decompress_initrd(payload: bytes) -> bytes:
    if payload[:4] == ZSTD_MAGIC:
        from compression import zstd
        return zstd.decompress(payload)
    if payload[:3] == GZIP_MAGIC:
        return gzip.decompress(payload)
    raise AssertionError(f"initramfs is neither zstd nor gzip compressed: {payload[:8].hex()}")


def verify_boot_bin(boot_bin: bytes, require_initrd: bool = False, installer: bool = False,
                    system: Path | None = None) -> None:
    fdt_off, fdt_size = locate_fdt(boot_bin)
    aura_part = boot_bin[:fdt_off]
    if installer:
        # os-install replaces root= with the target PARTUUID. The OEM layout
        # has only / in initrd fstab. Generating it again conflicts with root=.
        start = aura_part.rfind(b"chosen.bootargs=")
        assert start >= 0 and aura_part.endswith(b"\n"), "missing chosen.bootargs"
        tokens = aura_part[start + len(b"chosen.bootargs="):].decode().split()
        for expected in INSTALLER_ARGS:
            key = expected.split("=")[0] + "="
            assert [t for t in tokens if t.startswith(key)] == [expected], f"expected exactly one {expected}"
        require_initrd = True
    assert any(m in aura_part for m in GPU_MARKERS), "aura built without ESP_STAGE2=1 (missing T6041 GPU handoff marker)!"
    assert DCP_UUID_26B131 in aura_part, "aura missing 27.2.1 DCP UUID (71F140DC-F18D-31B3-9772-537A5CC8400D)!"

    fdt_blob = boot_bin[fdt_off : fdt_off + fdt_size]
    assert fdt_blob[:4] == FDT_MAGIC, "FDT magic missing!"
    assert b"apple,j616c" in fdt_blob and b"apple,t6041" in fdt_blob, "FDT is not t6041-j616c.dtb!"

    post_fdt = fdt_off + fdt_size
    assert boot_bin[post_fdt : post_fdt + 3] == GZIP_MAGIC, (
        f"Padding or bad magic between FDT and Image.gz at {hex(post_fdt)}: "
        f"{boot_bin[post_fdt : post_fdt + 8].hex()}"
    )

    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    kernel_raw = dec.decompress(boot_bin[post_fdt:]) + dec.flush()
    assert dec.eof, "Truncated Image.gz stream in boot.bin!"
    assert kernel_raw[0x38:0x3C] == ARM64_KERNEL_MAGIC, "Decompressed Image is not an ARM64 Linux kernel!"
    if system:
        kernel = (system / "kernel").read_bytes()
        if kernel.startswith(GZIP_MAGIC):
            kernel = gzip.decompress(kernel)
        assert kernel_raw == kernel, "boot.bin kernel differs from the OEM system"
        require_initrd = True

    trailing = dec.unused_data
    initrd_size = 0
    if trailing:
        hdr_len = len(INITRAMFS_MAGIC)
        assert trailing.startswith(INITRAMFS_MAGIC) and len(trailing) >= hdr_len + 4, (
            f"Unexpected trailing payload after Image.gz: {trailing[:18]!r}"
        )
        (initrd_size,) = struct.unpack_from("<I", trailing, hdr_len)
        initrd_payload = trailing[hdr_len + 4 :]
        assert len(initrd_payload) == initrd_size, (
            f"aura_initramfs length mismatch: header={initrd_size}, actual={len(initrd_payload)}"
        )
        if system:
            assert initrd_payload == (system / "initrd").read_bytes(), "boot.bin initrd differs from the OEM system"
        cpio = decompress_initrd(initrd_payload)
        assert b"nvme-apple.ko" in cpio or b"nvme_apple.ko" in cpio, "initrd missing nvme-apple.ko!"
        assert b"apple-sart.ko" in cpio, "initrd missing apple-sart.ko!"
        assert (
            b"apple,t6041-dcp" in cpio or b"apple,t6041-dcp" in kernel_raw
        ), "neither kernel nor initrd (appledrm.ko) has T6041 DCP support!"
    else:
        if require_initrd:
            raise AssertionError("boot.bin missing required aura_initramfs payload!")
        assert DCP_UUID_26B131 in kernel_raw or b"apple,t6041-dcp" in kernel_raw, (
            "monolithic kernel missing T6041 DCP support and no aura_initramfs provided!"
        )

    print(
        f"[verify-boot-bin] PASS: len={len(boot_bin)} fdt_off={hex(fdt_off)} "
        f"fdt_size={fdt_size} post_fdt={hex(post_fdt)} kernel_raw={len(kernel_raw)} "
        f"initrd={initrd_size}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", type=Path, help="Verify an existing boot.bin and exit")
    ap.add_argument("--system", type=Path, help="Match embedded kernel and initrd to this toplevel during verification")
    ap.add_argument("--aura", type=Path)
    ap.add_argument("--dtb", type=Path)
    ap.add_argument("--image-gz", type=Path)
    ap.add_argument("--initrd", type=Path)
    ap.add_argument("--bootargs-json", type=Path)
    ap.add_argument("--root", default=None)
    ap.add_argument("--installer", action="store_true", help="J616c OEM single-root image stamped by os-install")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    if args.verify:
        verify_boot_bin(args.verify.read_bytes(), installer=args.installer, system=args.system)
        return 0

    if not (args.aura and args.dtb and args.image_gz and args.out):
        ap.error("--aura, --dtb, --image-gz, and --out are required unless --verify is used")

    aura_bytes = args.aura.read_bytes()
    dtb_bytes = args.dtb.read_bytes()
    img_bytes = args.image_gz.read_bytes()
    initrd_record = b""
    if args.initrd:
        initrd_bytes = args.initrd.read_bytes()
        initrd_record = INITRAMFS_MAGIC + struct.pack("<I", len(initrd_bytes)) + initrd_bytes

    if args.bootargs_json:
        params = list(json.loads(args.bootargs_json.read_text()))
    else:
        params = [
            "user4k=on",
            "console=tty0",
            "fbcon=font:TER16x32",
            "loglevel=3",
            "panic=0",
            "log_buf_len=16M",
            "systemd.unit=graphical.target",
        ]

    if args.installer and (not args.initrd or args.root is not None):
        ap.error("--installer requires --initrd and supplies its own root device")
    root_args = INSTALLER_ARGS if args.installer else [
        "root=" + (args.root or ("fstab" if args.initrd else "PARTLABEL=os"))
    ]
    extra = [
        *root_args,
        "rootwait",
        "rw",
        "init=/nix/var/nix/profiles/system/init",
        "firmware_class.path=/var/lib/os/firmware",
    ]
    for item in extra:
        key = item.split("=")[0]
        if not any(p == item or p.startswith(key + "=") for p in params):
            params.append(item)

    line_prefix = f"chosen.bootargs={' '.join(params)}"
    pad_base = len(aura_bytes) + len(line_prefix.encode("utf-8")) + 1
    pad_spaces = (8 - (pad_base % 8)) % 8
    bootargs_bytes = (line_prefix + (" " * (pad_spaces + 32)) + "\n").encode("utf-8")
    assert (len(aura_bytes) + len(bootargs_bytes)) % 8 == 0

    boot_bin = aura_bytes + bootargs_bytes + dtb_bytes + img_bytes + initrd_record
    verify_boot_bin(boot_bin, require_initrd=bool(args.initrd), installer=args.installer)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(boot_bin)
    print(f"[build-boot-bin] wrote {args.out} ({len(boot_bin)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
