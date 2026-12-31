#!/usr/bin/env python3
"""Turn a measured launch or saved edit into a separate, reproducible Blood policy."""
import argparse
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import build
from build import freeze_package, keep_package
from loop import edit, emit, ranking, specialization
from run import lab


def select(record):
    entries = record["rows"]
    if not entries:
        raise ValueError("No recorded trials")
    repeats = record.get("repeat", 1)
    if not isinstance(repeats, int) or not 1 <= repeats <= 64:
        raise ValueError("Invalid trial count")
    for row in entries:
        if row.get("exact") and (row["differences"] or not 0 <= row["rel_l2"] < 0.005
                                 or not 0 < row["candidate_us"] < math.inf or row.get("rejected")):
            raise ValueError("Inconsistent trial result")
    ordered = ranking(entries, repeats)
    if not ordered:
        raise ValueError("No launch passed every repetition")
    best = ordered[0]
    mesa, tokens = record["mesa"], record["tokens"]
    if (mesa not in (26, 27) or not isinstance(tokens, int) or tokens not in (1, 2, 3, 4, 32, 64, 128, 256, 512)
            or best["groups"] not in (1, 2, 4, 8, 16)):
        raise ValueError("Unexpected driver or launch parameters")
    if not record["scan"] and not re.fullmatch("[0-9a-f]{64}", best.get("policy_sha256") or ""):
        raise ValueError("Use a width scan or an edit recorded with --keep-passing")
    if best.get("candidate") is not None and record["scan"]:
        raise ValueError("A width scan cannot contain external candidates")
    return best


def check_launch(lib, record, best):
    shape = specialization(record["matrix"], record["tokens"])
    groups, rows, lanes, shader = emit(lib, record["mesa"], 0, shape, record["tokens"],
                                      with_pack=record.get("with_pack", False))
    if (groups != best["groups"] or lanes != best["lanes"] or rows != best["rows_per_group"]
            or hashlib.sha256(shader).hexdigest() != best["source_sha256"]):
        raise ValueError("Rebuilt launch or shader differs from the GPU trial")


def prepare(record, best, source, work):
    mesa, tokens = record["mesa"], record["tokens"]
    shape = specialization(record["matrix"], tokens)
    bits, k, n = shape
    if not record["scan"]:
        source = lab / "policies" / best["policy_sha256"]
    digest = freeze_package(source, work)
    if not record["scan"]:
        if digest != best["policy_sha256"]:
            raise ValueError("Saved source has changed")
        if best.get("candidate") is None:
            return
        # Comparisons override the requested number of SIMD groups. Check
        # the candidate's own default before specializing the tested shape.
        with tempfile.TemporaryDirectory(dir=work.parent) as tmp:
            build.blood("policy", dest=Path(tmp), folder=work, quiet=True)
            current = ctypes.CDLL(str(Path(tmp) / "libagx_policy.so"))
    else:
        current = ctypes.CDLL(str(build.bin_dir / "libagx_policy.so"))
    width, _, lanes, _ = emit(current, mesa, 0, shape, tokens)
    if lanes != best["lanes"]:
        raise ValueError("This lane change affects several batch sizes. Test it as a source edit first.")
    if width == best["groups"]:
        return
    # Change only the tested shape. Avoid enabling any probe-only path.
    plan = work / "plan.blood"
    guard = "    if m == 0 || m > 8192 { return 0 }"
    override = (f"\n    if mesa == {mesa} && bits == {bits} && k == {k} && n == {n} && m == {tokens} "
                f"{{ return {best['groups']} }}")
    edit(plan, plan.read_text(), guard, guard + override)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("record", type=Path, help="one JSON file written by loop.py")
    ap.add_argument("--copy-to", metavar="NAME", help="also build an independent, verified backend")
    args = ap.parse_args()
    build.require_build()
    try:
        record = json.loads(args.record.read_text())
        best = select(record)
        with tempfile.TemporaryDirectory(dir=lab) as tmp:
            root = Path(tmp)
            prepare(record, best, build.here / "policy", root / "policy")
            digest = freeze_package(root / "policy", root / "check")
            build.blood("policy", dest=root, folder=root / "check", quiet=True)
            check_launch(ctypes.CDLL(str(root / "libagx_policy.so")), record, best)
            saved = keep_package(root / "check", digest, lab / "policies")
        print(f"Verified workgroup count {best['groups']} over {best['trials']} trial(s), {best['median_us']:.3f} µs")
        print(f"Source {saved}")
        if args.copy_to is not None:
            cmd = [sys.executable, "-B", build.here / "build.py"]
            subprocess.run([*cmd, "--copy-to", args.copy_to], check=True)
            env = dict(os.environ, AGX_BUILD_VARIANT=args.copy_to)
            subprocess.run([*cmd, "policy", "--verify", "--source", saved], env=env, check=True)
            library = lab / "variants" / args.copy_to / "bin" / "libagx_policy.so"
            check_launch(ctypes.CDLL(str(library)), record, best)
            print(f"Independent build verified for Mesa {record['mesa']}. Set AGX_BUILD_VARIANT={args.copy_to}.")
    except (ValueError, OSError, KeyError, TypeError) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
