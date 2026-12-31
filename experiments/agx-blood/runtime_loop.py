#!/usr/bin/env python3
"""Try Blood queue and memory edits with fresh handles and no model loading."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import tempfile
import time

import build
import run
from server import save_result


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 3)


def validate(name, data):
    traces = re.findall(r"^\[agb\] alloc=(\d+) free=(\d+) submit=(\d+) wait=(\d+)", data, re.M)
    if len(traces) != 1:
        raise RuntimeError("Expected one Blood queue trace")
    alloc, freed, submit, waits = map(int, traces[0])
    if not alloc or alloc != freed or not waits:
        raise RuntimeError("Invalid allocation or wait counters")
    metrics = {name + "_" + key: val for key, val in
               (("alloc", alloc), ("free", freed), ("submit", submit), ("wait", waits))}
    if name == "queue":
        match = re.search(r"^PASS runtime=1 samples=500 median_us=([0-9.]+) p95_us=([0-9.]+)$", data, re.M)
        if submit != 807 or not match:
            raise RuntimeError("Queue check failed")
        metrics.update(median_us=float(match[1]), p95_us=float(match[2]))
    elif name == "workspace":
        if submit != 3 or not re.search(r"^PASS runtime=1 outputs=7676928 scratch_bytes=41943040$", data, re.M):
            raise RuntimeError("Scratch check failed")
    else:
        raise ValueError(name)
    return metrics


def check_gpu(root, name, env):
    # Load a fresh process for every case. A queue may have in-flight GPU
    # references, so unloading a live runtime on a source change is unsafe.
    path = root / (name + ".log")
    with path.open("w") as log:
        rc, lock_ms = run.timed_guarded([build.bin_dir / (name + "_test")], env, log, log, 30)
    data = path.read_text(errors="replace")
    try:
        if rc:
            raise RuntimeError(f"{name} exited {rc}")
        return {**validate(name, data), name + "_lock_ms": round(lock_ms, 3)}
    except RuntimeError:
        print(data[-1800:], flush=True)
        raise


def attempt(args, root, row):
    env = run.environment("runtime", trace=True)
    row["base_build"] = env["AGB_BUILD_ID"]
    manifest = build.require_build()
    if manifest.get("native") != build.native_inputs() or manifest.get("cache") != build.native_cache():
        raise RuntimeError("Cached native code changed. Run python3 build.py --verify.")
    if not (root / "mock.o").exists():
        shutil.copyfile(build.bin_dir / "agx_runtime.h", root / "agx_runtime.h")
        build.run([build.cc, "-O2", "-std=c++17", *build.includes, "-c", build.here / "test_runtime.cpp",
                   "-o", root / "mock.o"])
    elif (root / "agx_runtime.h").read_bytes() != (build.bin_dir / "agx_runtime.h").read_bytes():
        raise RuntimeError("Runtime interface changed. Restart this session.")
    snapshot = root / "runtime"
    row["step"] = "snapshot"
    row["digest"] = build.freeze_package(args.source, snapshot, "runtime")
    row["step"] = "build"
    build.blood("runtime", verify=args.release, dest=root, folder=snapshot, same_abi=True,
                dev=not args.release, quiet=True)
    build.backend_link(sorted(build.local.glob("*.cpp.o")), root, root)
    row["step"] = "host"
    build.run([build.cc, root / "mock.o", root / "libagx_runtime.a", "-pthread", "-ldl", "-o", root / "test_runtime"])
    build.run([root / "test_runtime"], stdout=subprocess.DEVNULL, timeout=10)
    if args.release:
        build.verify_retirement(root)
    if args.gpu:
        env.update(LD_LIBRARY_PATH=f"{root}:{build.bin_dir}", GGML_AGX_HAZARD_CHECK="1")
        run.event_wait(env, args.event_us)
        for name in (("queue", "workspace") if args.workspace else ("queue",)):
            row["step"] = name
            row.update(check_gpu(root, name, env))
    if args.keep_passing:
        row["step"] = "save"
        build.keep_package(snapshot, row["digest"], run.lab / "runtimes", "runtime")
    row["step"] = "pass"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", type=Path, default=build.here / "runtime")
    ap.add_argument("--interactive", action="store_true", help="check every time you press Enter, q to quit")
    ap.add_argument("--release", action="store_true", help="verify the optimized runtime, including the VM unbind test")
    ap.add_argument("--gpu", action="store_true", help="also run 807 AGX submissions after host checks")
    ap.add_argument("--workspace", action="store_true", help="also check live scratch retirement, implies --gpu")
    ap.add_argument("--event-us", type=int)
    ap.add_argument("--keep-passing", action="store_true", help="archive successful source snapshots by digest")
    ap.add_argument("--label", default="runtime-live")
    args = ap.parse_args()
    args.gpu |= args.workspace
    if args.event_us is not None and (not args.gpu or not 0 <= args.event_us <= 60000):
        ap.error("--event-us requires --gpu or --workspace and a value from 0 to 60000")
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        ap.error("expected a single label")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.setdefault("XDG_CACHE_HOME", str(build.out / "xdg-cache"))
    build.require_build()
    dst = run.lab / "logs" / args.label / "runtime-edits.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory(dir=build.out) as tmp, (build.out / "build.lock").open("a") as guard:
        while True:
            if args.interactive:
                try:
                    if input("Enter to test, q to quit > ").strip().lower() in ("q", "quit"):
                        break
                except EOFError:
                    break
            start = time.perf_counter()
            row = dict(trial=len(rows) + 1, step="setup", release=args.release, gpu=args.gpu,
                       workspace=args.workspace, event_us=args.event_us,
                       mesa=27 if "aurora_icd" in os.getenv("VK_DRIVER_FILES", "") else 26)
            fcntl.flock(guard, fcntl.LOCK_SH)
            try:
                attempt(args, Path(tmp), row)
            except (SystemExit, subprocess.SubprocessError, RuntimeError, OSError, ValueError) as exc:
                print(f"Failed at {row['step']}: {exc}", flush=True)
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)
            row["elapsed_ms"] = elapsed(start)
            if args.gpu:
                row["active_ms"] = round(row["elapsed_ms"] - row.get("queue_lock_ms", 0)
                                         - row.get("workspace_lock_ms", 0), 3)
            rows.append(row)
            save_result(dst, rows)
            print(json.dumps(row), flush=True)
            if row["step"] in ("queue", "workspace"):
                raise SystemExit("Stopped after GPU check failure")
            if not args.interactive:
                break
    if rows and rows[-1]["step"] != "pass":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
