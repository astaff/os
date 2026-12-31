#!/usr/bin/env python3
"""Build an optional shader experiment in a separate directory, or check its provenance."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import build


def check(directory, manifest):
    native = build.hashes(p for pat in ("*.patch", "*.h", "*.inc") for p in directory.glob(pat))
    if manifest.get("native") != native:
        raise ValueError("Unexpected native inputs in variant")
    for part in ("policy", "runtime"):
        expected = dict(dev=False, verified=True, inputs=build.package_inputs(part, directory / part))
        if manifest.get(part) != expected:
            raise ValueError(f"Unexpected {part} inputs or verification status")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("patch", choices=["minbest", "sumport"], nargs="+")
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--build", metavar="NEW_NAME", help="create a new isolated release")
    action.add_argument("--check", metavar="EXISTING_NAME", help="compare the sources with its manifest")
    args = p.parse_args()
    name = args.build if args.build is not None else args.check
    if not name or name in (".", "..") or Path(name).name != name:
        p.error("Use a single variant name")
    if len(args.patch) != len(set(args.patch)):
        p.error("Use each patch once")

    parent = build.root / "build"
    variant = parent / "agx-blood" / "variants" / name
    parent.mkdir(exist_ok=True)
    env = dict(os.environ, AGX_BUILD_VARIANT=name)
    with tempfile.TemporaryDirectory(dir=parent, prefix="agx-source-") as folder:
        directory = Path(folder)
        for part in ("policy", "runtime"):
            shutil.copytree(build.here / part, directory / part)
        for pat in ("*.patch", "*.h", "*.inc", "*.cpp", "*.py"):
            for source in build.here.glob(pat):
                shutil.copyfile(source, directory / source.name)
        for trial in args.patch:
            patch = build.here / "trials" / (trial + ".patch")
            subprocess.run(["patch", "--fuzz=0", "--batch", "--quiet", "-p1", "-i", patch],
                           cwd=directory, check=True)
        if args.build:
            variant.mkdir(parents=True, exist_ok=False)
            subprocess.run([sys.executable, "-B", "build.py", "--verify"], env=env, cwd=directory, check=True)
        check(directory, json.loads((variant / "bin/ready.json").read_bytes()))
        subprocess.run([sys.executable, "-B", "-c", "import build; build.require_build()"],
                       env=env, cwd=directory, check=True)
    print("Verified the candidate inputs and library hashes for", name)


if __name__ == "__main__":
    main()
