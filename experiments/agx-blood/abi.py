#!/usr/bin/env python3
"""Verify the Aurora compiler patch separately from the Blood backend."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import build
from run import environment, guarded, lab


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    origin_group = ap.add_mutually_exclusive_group()
    origin_group.add_argument("--installed", action="store_true", help="try the original installed compiler")
    origin_group.add_argument("--system", action="store_true", help="use the current NixOS package on Aurora 27")
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--reuse", action="store_true")
    args = ap.parse_args()
    folder = lab / "abi"
    folder.mkdir(parents=True, exist_ok=True)
    origin = "system" if args.system else "installed" if args.installed else "standalone"
    env = environment("system") if args.system else dict(os.environ)
    lib = (Path(shutil.which("llama-bench", path=env["PATH"])).resolve().parents[1] / "lib"
           if args.system else build.lib)
    exe = folder / origin
    objects = [build.here / "abi_test.cpp"]
    if not args.reuse:
        if origin == "standalone":
            compiler = folder / "agx-compiler.cpp"
            shutil.copyfile(build.agx / compiler.name, compiler)
            build.run(["patch", "--quiet", "--batch", "--fuzz=0", "-p4", "-i",
                       build.here / "aurora27.patch"], cwd=folder)
            objects.append(compiler)
        # Use only the pristine ggml headers and the installed library.
        flags = [f for f in build.cflags if f not in (f"-I{build.local}", f"-I{build.bin_dir}", f"-I{build.here}")]
        link = [flag.replace(str(build.lib), str(lib)) for flag in build.link]
        build.run([build.cc, *flags, *objects, f"-L{lib}", "-l:libggml-agx.so.1", *link, "-o", exe])
    if args.build_only:
        return 0
    env.pop("LD_LIBRARY_PATH", None)
    mesa = 27 if Path(env["VK_DRIVER_FILES"]).name == "aurora_icd.aarch64.json" else 26
    env["GGML_AGX_SHADERDB"] = "1"
    if origin != "standalone":
        env.pop("GGML_AGX_AURORA27", None)
    with tempfile.TemporaryDirectory(prefix=f"cache-{origin}-", dir=folder) as cache:
        env["GGML_AGX_CACHE_DIR"] = cache
        return exercise(exe, env, mesa, folder, origin)


def exercise(exe, env, mesa, folder, origin):
    for stage in ("fresh", "populate", "read"):
        run_env = dict(env)
        if stage == "fresh":
            run_env.update(GGML_AGX_NO_CACHE="1", GGML_AGX_NO_GLSL_CACHE="1", MESA_SHADER_CACHE_DISABLE="true")
        log = folder / f"{origin}-{mesa}-{stage}.log"
        with log.open("w") as out:
            rc = guarded([exe, "872" if mesa == 27 else "824"], run_env, out, subprocess.STDOUT, 60)
        print(log.name, rc)
        for line in log.read_text().splitlines():
            if rc or line.startswith("PASS") or "ABI calibrated" in line:
                print(line)
        if rc:
            return rc
        text = log.read_text()
        if text.count("PASS push_bytes=") != 3 or text.count("[cached]") != (3 if stage == "read" else 0):
            raise SystemExit(f"Unexpected test or compiler-cache result in {log}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
