#!/usr/bin/env python3
"""Assemble and verify Stage 2 boot.bin for Apple Silicon MacBooks (M1-M4).

Layout (zero padding between FDTs, Image.gz, and optional aura_initramfs):
  aura_stage2.bin
  | chosen.bootargs=<...><spaces>\n (8-byte aligned)
  | DTB_1 [| DTB_2 ... | DTB_N] (each 8-byte aligned via FDT totalsize, zero inter-DTB padding)
  | Image.gz
  [| b"aura_initramfs" + u32_le(len(initrd)) + initrd]
"""
import argparse
import gzip
import json
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

FDT_MAGIC = b"\xd0\x0d\xfe\xed"
ARM64_KERNEL_MAGIC = b"ARM\x64"
GZIP_MAGIC = b"\x1f\x8b\x08"
INITRAMFS_MAGIC = b"aura_initramfs"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
INSTALLER_ARGS = ["root=LABEL=os", "rd.fstab=no", "rootfstype=ext4", "rootflags=noatime"]

MACBOOK_DTB_STEMS = (
    # M1 / M1 Pro / M1 Max
    "t8103-j293", "t8103-j313",
    "t6000-j314s", "t6000-j316s", "t6001-j314c", "t6001-j316c",
    # M2 / M2 Pro / M2 Max (+ -fw27 variants)
    "t8112-j413", "t8112-j413-fw27", "t8112-j415", "t8112-j415-fw27", "t8112-j493", "t8112-j493-fw27",
    "t6020-j414s", "t6020-j416s", "t6021-j414c", "t6021-j416c",
    # M3 / M3 Pro / M3 Max (+ -25g83 variants)
    "t8122-j504", "t8122-j613", "t8122-j613-25g83", "t8122-j615", "t8122-j615-25g83",
    "t6030-j514s", "t6030-j516s", "t6031-j514c", "t6031-j516c", "t6034-j514m", "t6034-j516m",
    # M4 / M4 Pro / M4 Max
    "t8132-j604", "t8132-j713", "t8132-j715",
    "t6040-j614s", "t6040-j616s", "t6041-j614c", "t6041-j616c",
)


def parse_fdt_header(data: bytes, off: int) -> tuple[int, int, int, int] | None:
    if off % 4 != 0 or off + 40 > len(data) or data[off : off + 4] != FDT_MAGIC:
        return None
    totalsize, off_dt_struct, off_dt_strings, off_mem_rsvmap, version = struct.unpack_from(">IIIII", data, off + 4)
    size_dt_strings, size_dt_struct = struct.unpack_from(">II", data, off + 32)
    if (
        totalsize < 40
        or off + totalsize > len(data)
        or not (16 <= version <= 17)
        or not (40 <= off_mem_rsvmap <= off_dt_struct < totalsize)
        or off_dt_strings + size_dt_strings > totalsize
        or off_dt_struct + size_dt_struct > totalsize
        or size_dt_struct == 0
    ):
        return None
    return totalsize, off_dt_struct, off_dt_strings, version


def locate_fdt(data: bytes) -> tuple[int, int]:
    pos = 0
    while True:
        off = data.find(FDT_MAGIC, pos)
        if off < 0:
            raise AssertionError("FDT magic (d00dfeed) not found in boot.bin")
        hdr = parse_fdt_header(data, off)
        if hdr is not None:
            return off, hdr[0]
        pos = off + 1


def prepare_dtb(dtb_path: Path) -> bytes:
    raw = dtb_path.read_bytes()
    hdr = parse_fdt_header(raw, 0)
    if hdr is None:
        raise AssertionError(f"Invalid FDT header in {dtb_path}")
    totalsize = hdr[0]
    blob = raw[:totalsize]

    # Strip /__symbols__ if present and fdtput + dtc are available, keeping an empty
    # /__symbols__ node so built-in kernel overlays still apply without blowing up size.
    if b"__symbols__\x00" in blob and shutil.which("fdtput") and shutil.which("dtc"):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_dtb = Path(tmpdir) / "in.dtb"
            out_dtb = Path(tmpdir) / "out.dtb"
            tmp_dtb.write_bytes(blob)
            subnodes = subprocess.run(
                ["fdtget", "-l", str(tmp_dtb), "/"],
                capture_output=True, text=True, check=False,
            )
            if subnodes.returncode == 0 and "__symbols__" in subnodes.stdout.splitlines():
                subprocess.run(["fdtput", "-r", str(tmp_dtb), "/__symbols__"], check=True)
                subprocess.run(["fdtput", "-c", str(tmp_dtb), "/__symbols__"], check=True)
                subprocess.run(["dtc", "-q", "-a", "8", "-I", "dtb", "-O", "dtb", "-o", str(out_dtb), str(tmp_dtb)], check=True)
                blob = out_dtb.read_bytes()

    hdr = parse_fdt_header(blob, 0)
    assert hdr is not None, f"Prepared FDT invalid for {dtb_path}"
    totalsize = hdr[0]
    blob = bytearray(blob[:totalsize])
    aligned = (len(blob) + 7) & ~7
    if aligned != len(blob):
        blob.extend(b"\x00" * (aligned - len(blob)))
        struct.pack_into(">I", blob, 4, aligned)
    return bytes(blob)


def resolve_dtbs(dtb_args: list[Path], dtb_dir: Path | None, boards: list[str]) -> list[Path]:
    paths: list[Path] = list(dtb_args)
    if dtb_dir is not None:
        raw_boards: list[str] = []
        for item in boards:
            for part in item.split(","):
                part = part.strip()
                if part:
                    raw_boards.append(part)
        stems = raw_boards or list(MACBOOK_DTB_STEMS)
        for entry in stems:
            stem = entry[:-4] if entry.endswith(".dtb") else entry
            direct = dtb_dir / f"{stem}.dtb"
            if direct.is_file():
                paths.append(direct)
                continue
            matches = sorted(dtb_dir.glob(f"*-{stem}.dtb"))
            if len(matches) == 1:
                paths.append(matches[0])
                continue
            raise FileNotFoundError(f"Could not resolve DTB for '{entry}' in {dtb_dir}")
    if not paths:
        raise ValueError("No DTBs specified (use --dtb or --dtb-dir)")
    return paths


def decompress_initrd(payload: bytes) -> bytes:
    if payload[:4] == ZSTD_MAGIC:
        from compression import zstd
        return zstd.decompress(payload)
    if payload[:3] == GZIP_MAGIC:
        return gzip.decompress(payload)
    raise AssertionError(f"initramfs is neither zstd nor gzip compressed: {payload[:8].hex()}")


def board_compat_tokens(board: str) -> list[bytes]:
    b = board.removesuffix(".dtb").lower()
    if b.startswith("apple,"):
        return [b.encode("ascii")]
    if "-" in b and b.split("-", 1)[0].startswith("t"):
        # Stem like t6041-j616c or t8112-j413-fw27
        parts = b.split("-")
        return [f"apple,{parts[0]}".encode("ascii"), f"apple,{parts[1]}".encode("ascii")]
    return [f"apple,{b}".encode("ascii")]


def verify_boot_bin(boot_bin: bytes, require_initrd: bool = False, installer: bool = False,
                    system: Path | None = None, require_boards: list[str] | None = None) -> None:
    first_fdt_off, _ = locate_fdt(boot_bin)
    aura_part = boot_bin[:first_fdt_off]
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
    assert b"aurora,aura-stage2-version" in aura_part or b"FDT: GPU" in aura_part, (
        "aura built without ESP_STAGE2=1 (missing aurora,aura-stage2-version / FDT: GPU marker)!"
    )

    fdt_blobs: list[bytes] = []
    pos = first_fdt_off
    while pos + 4 <= len(boot_bin) and boot_bin[pos : pos + 4] == FDT_MAGIC:
        hdr = parse_fdt_header(boot_bin, pos)
        assert hdr is not None, f"Invalid contiguous FDT header at {hex(pos)}"
        totalsize = hdr[0]
        fdt_blobs.append(boot_bin[pos : pos + totalsize])
        pos += totalsize

    assert fdt_blobs, "No FDT blobs found in boot.bin!"
    assert any(b"apple," in blob for blob in fdt_blobs), "FDT blobs lack Apple Silicon compatible strings!"
    if require_boards:
        for req in require_boards:
            for tok in board_compat_tokens(req):
                assert any(tok in blob for blob in fdt_blobs), (
                    f"Required board compatible {tok.decode()} missing from boot.bin FDTs!"
                )

    post_fdt = pos
    assert boot_bin[post_fdt : post_fdt + 3] == GZIP_MAGIC, (
        f"Padding or bad magic between last FDT and Image.gz at {hex(post_fdt)}: "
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
            b"appledrm.ko" in cpio
            or b"apple-drm.ko" in cpio
            or b"apple,dcp" in cpio
            or b"apple,dcp" in kernel_raw
            or re.search(rb"apple,t[0-9]+-dcp", cpio)
            or re.search(rb"apple,t[0-9]+-dcp", kernel_raw)
        ), "neither kernel nor initrd (appledrm.ko) has Apple DCP support!"
    else:
        if require_initrd:
            raise AssertionError("boot.bin missing required aura_initramfs payload!")
        assert (
            b"apple,dcp" in kernel_raw
            or re.search(rb"apple,t[0-9]+-dcp", kernel_raw)
        ), "monolithic kernel missing Apple DCP support and no aura_initramfs provided!"

    print(
        f"[verify-boot-bin] PASS: len={len(boot_bin)} fdt_count={len(fdt_blobs)} "
        f"fdt_off={hex(first_fdt_off)} dtbs_size={post_fdt - first_fdt_off} "
        f"post_fdt={hex(post_fdt)} kernel_raw={len(kernel_raw)} initrd={initrd_size}"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", type=Path, help="Verify an existing boot.bin and exit")
    ap.add_argument("--system", type=Path, help="Match embedded kernel and initrd to this toplevel during verification")
    ap.add_argument("--aura", type=Path)
    ap.add_argument("--dtb", type=Path, action="append", default=[], help="DTB path (may be repeated)")
    ap.add_argument("--dtb-dir", type=Path, help="Directory of Apple DTBs")
    ap.add_argument("--board", action="append", default=[], help="Board/DTB stem(s) under --dtb-dir (may be repeated)")
    ap.add_argument("--require-board", action="append", default=[], help="Require board compatible in verify")
    ap.add_argument("--image-gz", type=Path)
    ap.add_argument("--initrd", type=Path)
    ap.add_argument("--bootargs-json", type=Path)
    ap.add_argument("--root", default=None)
    ap.add_argument("--installer", action="store_true", help="OEM single-root image stamped by os-install")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    if args.verify:
        verify_boot_bin(
            args.verify.read_bytes(),
            installer=args.installer,
            system=args.system,
            require_boards=args.require_board,
        )
        return 0

    if not (args.aura and (args.dtb or args.dtb_dir) and args.image_gz and args.out):
        ap.error("--aura, --dtb (or --dtb-dir), --image-gz, and --out are required unless --verify is used")

    dtb_paths = resolve_dtbs(args.dtb, args.dtb_dir, args.board)
    dtb_bytes = b"".join(prepare_dtb(p) for p in dtb_paths)

    aura_bytes = args.aura.read_bytes()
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
    verify_boot_bin(
        boot_bin,
        require_initrd=bool(args.initrd),
        installer=args.installer,
        require_boards=args.require_board or [p.stem for p in dtb_paths],
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(boot_bin)
    print(f"[build-boot-bin] wrote {args.out} ({len(boot_bin)} bytes, {len(dtb_paths)} DTBs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
