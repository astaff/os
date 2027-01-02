"""Check a NixOS MacBook release image before signing, including the packed root inode."""
from compression import zstd
import hashlib
import json
from pathlib import Path
import struct
import sys


def require(condition, message):
    if not condition:
        raise SystemExit(f"image check failed: {message}")


def check_root(stream):
    # This builder uses 4 KiB ext4. Group descriptor 0 starts at block 1,
    # and inode 2 follows the reserved inode in that group's inode table.
    header = stream.read(8192)
    require(len(header) == 8192 and header[1080:1082] == b"\x53\xef", "missing ext4 superblock")
    require(struct.unpack_from("<I", header, 1048)[0] == 2, "expected 4 KiB blocks")
    inode_size = struct.unpack_from("<H", header, 1112)[0]
    table = struct.unpack_from("<I", header, 4096 + 8)[0]
    require(2 <= table < 32768 and 128 <= inode_size <= 4096, "unexpected inode layout")
    stream.seek(table * 4096 + inode_size)
    mode = int.from_bytes(stream.read(2), "little")
    require(mode == 0o40755, f"ext4 / mode {mode:06o}, expected 040755")


def check_bundle(bundle, edition):
    meta = json.loads((bundle / "os-rootfs.json").read_text())
    require(meta.get("dry_run") is False, "smoke image or missing dry_run flag")
    require(meta.get("label") == "os", "wrong root label")
    for flag in ("weights_included", "qwen4_bundled"):
        require(meta.get(flag) is (edition == "full"), f"{flag} disagrees with {edition}")
    image = bundle / "os-rootfs.img.zst"
    require(image.stat().st_size == meta["zst_bytes"], "compressed size mismatch")
    with zstd.open(image, "rb") as stream:
        check_root(stream)
    for filename, key in (("boot.bin", "boot_sha256"), ("m1n1.macho", "stage1_sha256"),
                          (image.name, "zst_sha256")):
        path = bundle / filename
        require(path.is_file() and path.stat().st_size > 0, f"missing or empty {filename}")
        expected = meta.get(key)
        if filename == "m1n1.macho" and expected is None:
            continue
        with path.open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == expected,
                    f"{filename} differs from build metadata")
    gib = 1 << 30
    print(max(40, (meta["raw_bytes"] + gib - 1) // gib + 12))


if __name__ == "__main__":
    check_bundle(Path(sys.argv[1]), sys.argv[2])
