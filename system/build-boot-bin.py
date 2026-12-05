#!/usr/bin/env python3
"""Assemble Stage 2 boot.bin for J616c (27.2.1 / 26B131) with Part 4 assertions.

Layout (zero padding between FDT and Image.gz):
  aura_stage2.bin | chosen.bootargs=<...><spaces>\n (4-byte aligned) | t6041-j616c.dtb | Image.gz
"""
import argparse
import gzip
import json
import struct
from pathlib import Path

DCP_UUID_26B131 = b"71F140DC-F18D-31B3-9772-537A5CC8400D"
GPU_MARKER = b"FDT: GPU: T6041"
FDT_MAGIC = b"\xd0\x0d\xfe\xed"
GZIP_MAGIC = b"\x1f\x8b\x08"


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


def verify_boot_bin(boot_bin: bytes) -> None:
    fdt_off, fdt_size = locate_fdt(boot_bin)
    aura_part = boot_bin[:fdt_off]
    assert GPU_MARKER in aura_part, "aura built without ESP_STAGE2=1 (missing 'FDT: GPU: T6041')!"
    assert DCP_UUID_26B131 in aura_part, "aura missing 27.2.1 DCP UUID (71F140DC-F18D-31B3-9772-537A5CC8400D)!"
    assert boot_bin[fdt_off : fdt_off + 4] == FDT_MAGIC, "FDT magic missing!"
    post_fdt = fdt_off + fdt_size
    assert boot_bin[post_fdt : post_fdt + 3] == GZIP_MAGIC, (
        f"Padding or bad magic between FDT and Image.gz at {hex(post_fdt)}: "
        f"{boot_bin[post_fdt : post_fdt + 8].hex()}"
    )
    kernel_raw = gzip.decompress(boot_bin[post_fdt:])
    assert DCP_UUID_26B131 in kernel_raw or (
        b"apple,t6041-dcp" in kernel_raw and b"mBoot-20457.41.3" in kernel_raw
    ), "kernel missing 27.2.1 DCP/GFX support!"
    print(
        f"[verify-boot-bin] PASS: len={len(boot_bin)} fdt_off={hex(fdt_off)} "
        f"fdt_size={fdt_size} post_fdt={hex(post_fdt)} (0 padding bytes) kernel_raw={len(kernel_raw)}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--aura", required=True, type=Path)
    ap.add_argument("--dtb", required=True, type=Path)
    ap.add_argument("--image-gz", required=True, type=Path)
    ap.add_argument("--bootargs-json", type=Path)
    ap.add_argument("--root", default="PARTLABEL=os")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    aura_bytes = args.aura.read_bytes()
    dtb_bytes = args.dtb.read_bytes()
    img_bytes = args.image_gz.read_bytes()

    if args.bootargs_json:
        params = list(json.loads(args.bootargs_json.read_text()))
    else:
        params = [
            "console=tty0",
            "fbcon=font:TER16x32",
            "loglevel=7",
            "nokaslr",
            "panic=0",
            "arm64_sw.hvhe=1",
            "idle=wfi",
            "id_aa64isar2.wfxt=0",
            "clk_ignore_unused",
            "pd_ignore_unused",
            "nvme_apple.flush_interval=0",
            "log_buf_len=16M",
            "m4max.daily=1",
            "m4max.profile=daily27-trial",
            "systemd.unit=graphical.target",
            "systemd.mask=j616c-sep.service",
            "systemd.mask=m4max-report.service",
            "module_blacklist=apple_sep",
            "apple_sep.xart_writes=0",
        ]

    # Ensure root=, init=, and firmware_class.path=/var/lib/os/firmware are present
    extra = [
        f"root={args.root}",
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
    # Reserve space so the installer can stamp a 36-char PARTUUID in place, and align to 8 bytes.
    pad_base = len(aura_bytes) + len(line_prefix.encode("utf-8")) + 1  # +1 for '\n'
    pad_spaces = (8 - (pad_base % 8)) % 8
    # Add extra 32 spaces (multiple of 8) for in-place PARTUUID stamping headroom
    bootargs_bytes = (line_prefix + (" " * (pad_spaces + 32)) + "\n").encode("utf-8")
    assert (len(aura_bytes) + len(bootargs_bytes)) % 8 == 0

    boot_bin = aura_bytes + bootargs_bytes + dtb_bytes + img_bytes
    verify_boot_bin(boot_bin)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(boot_bin)
    print(f"[build-boot-bin] wrote {args.out} ({len(boot_bin)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
