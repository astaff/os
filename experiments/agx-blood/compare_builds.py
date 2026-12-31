#!/usr/bin/env python3
"""Check a private Blood variant and compare the two builds in both run orders."""
import argparse
import csv
import os
from pathlib import Path
import shlex
import subprocess
import sys

from chat import settings
from paired import pair
from run import lab

here = Path(__file__).resolve().parent
order = ("a1", "b1", "b2", "a2")


def name(value):
    if not value or value in (".", "..") or Path(value).name != value:
        raise argparse.ArgumentTypeError("Use a single name")
    return value


def summarize(folder, labels, chat):
    def rows(file):
        with (folder / file).open(newline="") as f:
            return [row for row in csv.DictReader(f) if row["label"] in labels]

    def show(metric, values):
        if set(values) != set(labels):
            raise ValueError(f"Incomplete results for {metric}")
        a1, b1, b2, a2 = (values[label] for label in labels)
        if min(a1, b1, b2, a2) <= 0:
            raise ValueError(f"Missing measurement for {metric}")
        print(f"{metric} tokens/s  A {a1:.2f}, {a2:.2f}  B {b1:.2f}, {b2:.2f}  "
              f"mean change {(b1+b2)/(a1+a2)-1:+.2%}  "
              f"by order {b1/a1-1:+.2%}, {b2/a2-1:+.2%}")

    if chat:
        requests = rows("requests.csv")
        for other in labels[1:]:
            pair(requests, "qwen", (labels[0], "both", "1"), (other, "both", "1"),
                 draft="q4", require_identical=True)
        runs = rows("server.csv")
        if len(runs) != len(labels) or any(r["cases"] != "6" for r in runs):
            raise ValueError("Expected six coding requests in each server run")
        for metric in ("mean_ts", "request_ts"):
            show(metric, {r["label"]: float(r[metric]) for r in runs if r["suite"] == "coding"})
        cpu = {r["label"]: float(r["server_cpu_cores"]) for r in runs if r["suite"] == "coding"}
        a1, b1, b2, a2 = (cpu[l] for l in labels)
        print(f"Scheduled CPU cores  A {(a1+a2)/2:.3f}  B {(b1+b2)/2:.3f}")
    else:
        results = rows("bench.csv")
        if len(results) != 2 * len(labels):
            raise ValueError("Expected one prompt and one generation measurement per run")
        for metric in ("pp", "tg"):
            show(metric, {r["label"]: float(r["median_ts"]) for r in results if int(r[metric]) > 0})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("model", choices=("qwen", "muse"))
    p.add_argument("candidate", type=name)
    p.add_argument("--control", type=name, help="by default use the current private build")
    p.add_argument("--label", required=True, type=name)
    p.add_argument("--reference", type=name, help="existing parity.py label with the same driver and graph")
    p.add_argument("--chat", action="store_true", help="Qwen Q4 draft on six coding inputs instead of pp2048/tg128")
    p.add_argument("--pre-sums", type=int, choices=range(8), default=0, help="candidate-only sumport mask")
    p.add_argument("--event-us", type=int, help="same Blood event budget for both timed builds")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    qwen = args.model == "qwen"
    if qwen != (os.getenv("GGML_AGX_AURORA27") == "1"):
        p.error("Source env.sh with the Aurora 27 driver for Qwen and Mesa 26 for Muse")
    if not qwen and (args.chat or args.pre_sums):
        p.error("--chat and --pre-sums apply to Qwen")
    if args.event_us is not None and not 0 <= args.event_us <= 60000:
        p.error("Use an event budget between 0 and 60000 microseconds")
    if args.control == args.candidate and not args.pre_sums:
        p.error("Select a different variant or test the sumport mask")
    folder = lab / "comparisons" / args.label
    labels = [args.label + "-" + run for run in order]
    checks = [args.label + suffix for suffix in ("-check-a", "-check-b")]
    if not args.dry_run:
        if folder.exists() or any((lab / "logs" / tag).exists() for tag in labels + checks):
            p.error("Choose a fresh label for this comparison")
    _, _, base, _ = settings(args.model, "q4" if args.chat else "off", False, None)
    if qwen:
        base.update(OMP_PLACES="{5}:11:1", OMP_PROC_BIND="close", OMP_NUM_THREADS="11")
    base.setdefault("AGX_BENCH_WAIT", "3600")
    envs = {}
    for side, variant in (("a", args.control), ("b", args.candidate)):
        env = dict(base, AGX_BUILD_VARIANT=variant or "", GGML_AGX_PRE_SUMS=str(args.pre_sums if side == "b" else 0))
        if not args.dry_run:
            subprocess.run([sys.executable, "-B", "-c", "import build; build.require_build()"],
                           cwd=here, env=env, check=True)
            if side == "b" and args.pre_sums:
                lib = lab / "variants" / variant / "bin/libggml-agx.so.1"
                if b"GGML_AGX_PRE_SUMS" not in lib.read_bytes():
                    p.error("Build a candidate with the sumport patch first")
        envs[side] = env
    if not args.dry_run:
        folder.mkdir(parents=True)

    def execute(side, *parts):
        cmd = [sys.executable, "-Bu", *map(str, parts)]
        env = envs[side]
        print(side.upper(), env["AGX_BUILD_VARIANT"] or "default", "sums", env["GGML_AGX_PRE_SUMS"],
              shlex.join(cmd), flush=True)
        if not args.dry_run:
            subprocess.run(cmd, cwd=here, env=env, check=True)

    graph = ["--mask", "63", "--stable", "--fixed", "--limit-hc", "--pair", "--join", "--overlap", "--group"]
    cases = ["verify", "coding2", "batch", "long"] if qwen else ["verify", "decode", "long"]
    for i, side in enumerate(("a", "b")):
        ref = args.reference or (checks[0] if i else None)
        execute(side, "parity.py", "--model", args.model, "--label", checks[i], *(graph if qwen else []),
                *(["--reference", ref] if ref else []), "--cases", *cases)
    event = ["--event-us", args.event_us] if args.event_us is not None else []
    for run, label in zip(order, labels):
        flags = ["--model", args.model, "--label", label, "--kv", "f16", "--ubatch", 2048 if qwen else 512,
                 *(["--pin-workers"] if qwen else []), *event]
        if args.chat:
            execute(run[0], "server.py", "both", "--draft", "q4", "--depth", 1, "--tokens", 512, "--limit", 6,
                    "--suites", "coding", "--ctx", 8192, "--ple", "warm", "--with-projector", *flags)
        else:
            execute(run[0], "run.py", "bench", "both", "--batch", 2048, "--pp", 2048, "--tg", 128, "-r", 7, *flags)
    execute("a", "results.py", *checks, *labels, "--out", folder)
    if not args.dry_run:
        summarize(folder, labels, args.chat)
    if args.chat:
        execute("a", "report.py", folder, "--pair", labels[0], labels[1], "--pair", labels[3], labels[2])
    if not args.dry_run:
        print("Saved", folder)


if __name__ == "__main__":
    main()
