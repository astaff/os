#!/usr/bin/env python3
"""Run one serialized, time-limited experiment in a private process."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time

import build

lab = Path(__file__).resolve().parents[2] / "build/agx-blood"
modes = ("installed", "system", "control", "runtime", "stockwait", "kernels", "both", "draft")
prompt = ("When implementing a high performance GPU inference engine, explain the purpose "
          "of a timeline semaphore in two sentences. Then provide a short example.")


def reference_info(label, model, suffix, common, args, env):
    """Check comparability before reusing a saved full-vocabulary reference."""
    if not label or label in (".", "..") or Path(label).name != label:
        raise ValueError("Expected a single reference label")
    src = lab / "logs" / label
    ref = src / f"{model}{suffix}.bin"
    meta = src / f"{model}-dump-{args.reference_mode}{suffix}.meta.json"
    saved = json.loads(meta.read_text())
    expected = [*common, "--prompt", args.prompt, "--dump-logits", str(ref)]
    if saved["command"] != expected or saved["driver"] != os.path.realpath(env["VK_DRIVER_FILES"]):
        raise ValueError("Reference model, driver, prompt or shape differs")
    for key in ("GGML_AGX_W4_FUSE", "GGML_AGX_W5_FUSE", "GGML_AGX_STABLE_TOPK",
                "GGML_AGX_FIXED_GEMM", "GGML_AGX_JOIN_SHARED_GATE",
                "GGML_AGX_LIMIT_HC", "HK_TIER0_REOPT"):
        if saved["environment"].get(key) != env.get(key):
            raise ValueError(f"Reference differs in {key}")
    first = Path(env[model.upper()])
    weights = [first]
    if "-00001-of-" in first.name:
        count = int(first.stem.rsplit("-", 1)[1])
        weights = [first.with_name(first.name.replace("-00001-of-", f"-{i:05}-of-"))
                   for i in range(1, count + 1)]
    if any(p.stat().st_mtime_ns > ref.stat().st_mtime_ns for p in weights):
        raise ValueError("Model files changed since the reference was made")
    with ref.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if saved.get("sha256", digest) != digest:
        raise ValueError("Reference digest mismatch")
    return ref, dict(label=label, sha256=digest, mode=saved["mode"],
                     build=saved["environment"].get("AGB_BUILD_ID", saved["mode"])[:12])


def environment(mode, trace=False, stats=False):
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("AGB_") or name in ("GGML_AGX_STATS", "GGML_AGX_SHADERDB", "LD_LIBRARY_PATH"):
            env.pop(name)
    aurora = Path(env.get("VK_DRIVER_FILES", "")).name == "aurora_icd.aarch64.json"
    if mode == "system":
        # NixOS switched to a second PR #3 build during this study. Use the
        # matching executable, installed kernels and cache for the new build.
        prefix = Path("/run/current-system/sw/bin/llama-bench").resolve(strict=True).parents[1]
        library = prefix / "lib/libggml-agx.so.1"
        if not aurora or build.revision[:8] not in prefix.name or not library.is_file() or (
                b"aurora_icd.aarch64.json" not in library.read_bytes()):
            raise SystemExit("System comparison requires the Mesa 27 package and the Aurora ICD.")
        env.update(PATH=str(prefix / "bin") + os.pathsep + env["PATH"],
                   GGML_AGX_KERNEL_DIR=str(prefix / "share/ggml-agx/kernels"),
                   GGML_AGX_CACHE_DIR=env["GGML_AGX_CACHE_DIR"] + "-system",
                   AGB_BUILD_ID=prefix.name.split("-")[0])
    if aurora:
        if mode == "installed":
            raise SystemExit("The original installed build needs Mesa 26. Use system or control on Aurora 27.")
        env["GGML_AGX_AURORA27"] = "1"
    if mode not in ("installed", "system"):
        manifest = build.require_build()
        env["AGB_BUILD_ID"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        env["LD_LIBRARY_PATH"] = str(build.bin_dir)
    if mode in ("runtime", "stockwait", "both", "draft"):
        env["AGB_RUNTIME"] = "1"
    if mode == "stockwait":
        env["AGB_STOCK_WAIT"] = "1"
    if mode in ("kernels", "both", "draft"):
        env["AGB_KERNELS"] = "1"
    if mode == "draft":
        env["AGB_DRAFT"] = "1"
    if trace:
        env["AGB_TRACE"] = "1"
    if stats:
        env["GGML_AGX_STATS"] = "1"
    return env


def event_wait(env, us):
    if us is None:
        return
    if env.get("AGB_RUNTIME") != "1" or "AGB_STOCK_WAIT" in env:
        raise ValueError("An event budget requires Blood synchronization.")
    if not 0 <= us <= 60000:
        raise ValueError("Use 0–60000 microseconds for the event budget.")
    env["AGB_EVENT_US"] = str(us)


def timed_guarded(cmd, env, stdout, stderr, limit):
    """Return the exit status and milliseconds spent acquiring the GPU lock."""
    lock = Path.home() / "memo/results/benchmark.lock"
    if not lock.parent.is_dir():
        lock = lab / "benchmark.lock"
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with lock.open("a") as guard:
        # The parent, timeout and test share the same open file description.
        # No one can take over the device between timing and launching a test.
        fd = guard.fileno()
        start = time.perf_counter()
        acquired = subprocess.run(["flock", "-w", os.getenv("AGX_BENCH_WAIT", "180"), str(fd)],
                                  pass_fds=(fd,), stdout=stdout, stderr=stderr)
        lock_ms = (time.perf_counter() - start) * 1000
        if acquired.returncode:
            print(f"Could not acquire GPU lock {lock}", file=sys.stderr)
            return acquired.returncode, lock_ms
        result = subprocess.run(["timeout", "-k", "10", str(limit),
                                 "taskset", "-c", env.get("AGX_CPUS", "0,5-15"), *cmd],
                                pass_fds=(fd,), env=env, stdout=stdout, stderr=stderr)
        return result.returncode, lock_ms


def guarded(cmd, env, stdout, stderr, limit):
    return timed_guarded(cmd, env, stdout, stderr, limit)[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("test", choices=("bench", "dump", "compare", "probe", "queue", "order", "workspace",
                                     "bandwidth", "lifecycle"))
    ap.add_argument("mode", choices=modes)
    ap.add_argument("--model", choices=("muse", "qwen", "q8", "q4"), default="muse")
    ap.add_argument("--label", default="local")
    ap.add_argument("--reference", help="compare to an earlier dump in a separate label")
    ap.add_argument("--reference-mode", choices=("control", "installed", "system"), default="control")
    ap.add_argument("--trace", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--event-us", type=int, help="Blood CPU event polling budget per wait, 0 for blocking")
    ap.add_argument("--limit", type=int, default=360)
    ap.add_argument("--pp", type=int, default=256)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--ubatch", type=int, default=512)
    ap.add_argument("--kv", choices=("q8_0", "f16"), default="q8_0")
    ap.add_argument("--ctx", type=int, default=2048)
    ap.add_argument("--tg", type=int, default=64)
    ap.add_argument("--depth", type=int, default=0)
    ap.add_argument("--pin-workers", action="store_true", help="place the 11 CPU workers on cores 5–15")
    ap.add_argument("-r", type=int, default=5)
    ap.add_argument("--m", type=int, default=1)
    ap.add_argument("--steps", type=int, default=32)
    ap.add_argument("--prompt", default=prompt)
    args = ap.parse_args()
    if args.reference and (args.test != "compare" or args.reference == args.label):
        ap.error("--reference needs a comparison and a distinct output label")
    reference = None
    env = environment(args.mode, args.trace, args.stats)
    try:
        event_wait(env, args.event_us)
    except ValueError as error:
        ap.error(str(error))
    if not env.get("VK_DRIVER_FILES") or not env.get("AGX_VULKAN_ICD_LIB"):
        ap.error("Source experiments/agx-blood/env.sh first.")
    if args.batch < args.ubatch or args.ubatch < 1 or args.r < 1 or args.limit < 1:
        ap.error("Use positive sizes with batch >= ubatch.")
    if args.pin_workers and args.test != "bench":
        ap.error("--pin-workers is a llama-bench option.")
    if args.test == "bench" and (min(args.pp, args.tg, args.depth) < 0 or not (args.pp or args.tg)):
        ap.error("Select a nonnegative depth and at least one prompt or generation measurement.")
    if args.test == "lifecycle" and not 0 <= args.steps <= 256:
        ap.error("Use 0–256 decode steps for the lifecycle test.")
    folder = lab / "logs" / args.label
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        ap.error("Use a single directory name for the run label.")
    folder.mkdir(parents=True, exist_ok=True)
    test = args.test
    args_model = args.model
    suffix = f"-m{args.m}-n{args.steps}" if test in ("dump", "compare") else ""
    name = f"{args_model}-{test}-{args.mode}{suffix}"
    if test in ("queue", "probe", "order", "workspace", "bandwidth"):
        if args.mode not in ("control", "runtime", "stockwait"):
            ap.error("Use control, runtime, or stockwait for microbenchmarks.")
        if test == "workspace":
            env["GGML_AGX_HAZARD_CHECK"] = "1"
            if args.mode == "control":
                env["GGML_AGX_FIXED_GEMM"] = "1"
        name = f"{test}-{args.mode}"
        cmd = [build.bin_dir / ("probe" if test == "probe" else test + "_test")]
        if args.trace:
            env["GGML_AGX_SHADERDB"] = "1"
    else:
        model = env[args_model.upper()]
        if not Path(model).is_file():
            ap.error(f"Missing model {model}")
        common = ["-m", model, "-ngl", "99", "-fa", "on", "-b", str(args.batch), "-ub", str(args.ubatch)]
        if test == "bench":
            cmd = ["llama-bench", "--offline", *common, "-t", "11", "-ctk", args.kv, "-ctv", args.kv,
                   "-p", str(args.pp), "-n", str(args.tg), "-d", str(args.depth), "-r", str(args.r), "-o", "json"]
            if args.pin_workers:
                cmd += ["--cpu-mask", "0xffe0", "--cpu-strict", "1"]
            if args.trace:
                cmd += ["-v"]
        elif test == "lifecycle":
            if args.mode in ("installed", "system"):
                ap.error("The lifecycle test requires the private test hook.")
            cmd = [build.bin_dir / "lifecycle", model, str(args.r), str(args.steps)]
        else:
            ref = folder / f"{args_model}{suffix}.bin"
            cmd = ["llama-agx-logit-parity", *common, "--kv-type", args.kv, "-c", str(args.ctx),
                   "--batch-m", str(args.m), "--n-tokens", str(args.steps)]
            if test == "dump":
                cmd += ["--prompt", args.prompt, "--dump-logits", ref]
            else:
                if args.reference:
                    try:
                        ref, reference = reference_info(args.reference, args.model, suffix, cmd, args, env)
                    except (ValueError, KeyError, OSError) as exc:
                        ap.error(str(exc))
                if not ref.is_file():
                    ap.error(f"Run dump in {folder.name} first.")
                cmd += ["--compare-logits", ref, "--quiet-ok", "--strict-global"]
    out = folder / (name + {"bench": ".json", "probe": ".csv", "order": ".csv", "bandwidth": ".csv"}.get(test, ".txt"))
    log = folder / (name + ".log")
    info = {"command": list(map(str, cmd)), "mode": args.mode, "driver": os.path.realpath(env["VK_DRIVER_FILES"]),
            "cpu_mask": env.get("AGX_CPUS", "0,5-15"),
            "environment": {k: v for k, v in env.items()
                            if k.startswith(("GGML_AGX_", "AGB_", "HK_TIER0_", "OMP_", "GOMP_"))}}
    if reference:
        info["reference"] = reference
    meta = folder / (name + ".meta.json")
    meta.write_text(json.dumps(info, indent=2) + "\n")
    print("Running", name, "in", folder, flush=True)
    with out.open("w") as stream, log.open("w") as err:
        rc = guarded(cmd, env, stream, err, args.limit)
    if rc:
        print("\n".join(log.read_text(errors="replace").splitlines()[-10:]), file=sys.stderr)
    if not rc and test == "dump":
        with ref.open("rb") as stream:
            info["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        meta.write_text(json.dumps(info, indent=2) + "\n")
    if not rc and test == "bench":
        for row in json.loads(out.read_text()):
            if row["backends"] != "AGX":
                raise SystemExit("unexpected backend")
            print(f"pp{row['n_prompt']} tg{row['n_gen']} d{row['n_depth']} median "
                  f"{statistics.median(row['samples_ts']):.3f} t/s  {row['samples_ts']}", flush=True)
    elif test != "probe":
        print("\n".join(out.read_text(errors="replace").splitlines()[-10:]))
    if args.trace:
        print("\n".join(x for x in log.read_text(errors="replace").splitlines() if "[agb]" in x))
    return rc


if __name__ == "__main__":
    sys.exit(main())
