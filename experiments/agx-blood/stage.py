#!/usr/bin/env python3
"""Stage selected local GGUFs without replacing existing files or changing the archive."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

# Digests of the local PR archive. These files are optional for text chat.
auxiliary = {
    "draft": ("mtp-Qwen4-35B-A3B-Q8_0.gguf", 2006806176,
              "665a2bdff3350c3fece326cb27c93d181ef1a24eeaf7490cc07b9127714ab0e4"),
    "draft4": ("mtp-Qwen4-35B-A3B-Q4_0.gguf", 1069870752,
               "8dd9648352fd1f95c83998acac8850aa993dc24ced00209708212c1aa08a35a1"),
    "vision": ("mmproj-Qwen4-35B-A3B-Q8_0.gguf", 614194208,
               "a9a7a9f782a7865bf7df063814d0c7914d4c726979c397f9bcad7bd8a79cc491"),
}


def verify(file, size, digest):
    if file.is_symlink() or not file.is_file() or file.stat().st_size != size:
        raise ValueError(f"Unexpected file or size for {file}")
    with file.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"Digest mismatch for {file}")


def copy(source, folder, size, digest):
    target = folder / source.name
    if target.exists() or target.is_symlink():
        verify(target, size, digest)
        print("Already verified", target, flush=True)
        return
    if not source.is_file() or source.stat().st_size != size:
        raise ValueError(f"Missing or incomplete source {source}")
    if shutil.disk_usage(folder).free < size:
        raise OSError(f"Insufficient free space for {source.name}")
    # Publish the verified inode only if the destination is still absent.
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".agx-") as tmp:
        with source.open("rb") as stream:
            shutil.copyfileobj(stream, tmp, 8 << 20)
        tmp.flush()
        os.fsync(tmp.fileno())
        verify(Path(tmp.name), size, digest)
        os.link(tmp.name, target)
    directory = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    print("Verified", target, size, digest, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("models", nargs="+", choices=("muse", "qwen", *auxiliary))
    p.add_argument("--archive", type=Path, default=Path("/mnt/t7/artyom"))
    p.add_argument("--dest", type=Path, default=Path.home() / "models")
    args = p.parse_args()
    args.dest.mkdir(mode=0o700, exist_ok=True, parents=True)
    for entry in json.loads(Path(__file__).with_name("weights.json").read_text()):
        path = args.archive / Path(entry["url"]).name
        if ("muse" if path.name.startswith("Muse-") else "qwen") in args.models:
            copy(path, args.dest, entry["bytes"], entry["sha256"])
    archive = args.archive / "M4Max-Weights-2026-12-11/qwen4-35b-a3b"
    for key, (name, size, digest) in auxiliary.items():
        if key in args.models:
            copy(archive / name, args.dest, size, digest)


if __name__ == "__main__":
    main()
