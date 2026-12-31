#!/usr/bin/env python3
"""Compare the two Qwen graph policies on the same teacher-forced input."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

from chat import settings
from run import environment, guarded, lab
from server import check_server_log, save_result


def measure(text):
    # Values printed by llama.cpp's tools/perplexity. Retain the uncertainty
    # it reports for the paired measurement. Do not infer answer accuracy.
    def metric(key, uncertainty=False):
        pattern = re.escape(key) + r"\s*:\s*(-?[\d.eE+-]+)"
        if uncertainty:
            pattern += r"\s*±\s*([\d.eE+-]+)"
        found = re.search(pattern, text)
        if not found:
            raise ValueError(f"Missing {key} in llama-perplexity output")
        value = float(found.group(2 if uncertainty else 1))
        if not math.isfinite(value):
            raise ValueError(f"Non-finite {key}")
        return value
    return dict(base_ppl=metric("Mean PPL(base)"), ppl=metric("Mean PPL(Q)"),
                ratio=metric("Mean PPL(Q)/PPL(base)"), ratio_unc=metric("Mean PPL(Q)/PPL(base)", True),
                mean_kld=metric("Mean    KLD"), median_kld=metric("Median  KLD"),
                max_kld=metric("Maximum KLD"), same_top_pct=metric("Same top p"))


def configuration(stage):
    """Separate CPU placement, graph policy and the installed package."""
    if stage == "system":
        return "system", environment("system")
    if stage in ("native", "fixed", "runtime"):
        mode = "runtime" if stage == "runtime" else "control"
        env = environment(mode)
        if stage == "fixed":
            env["GGML_AGX_FIXED_GEMM"] = "1"
        return mode, env
    mode, _, env, _ = settings("qwen", "off", False, False)
    if stage == "matched":
        # Same graph switches and stable scratch layout, original CPU experts.
        mode = "control"
        env.pop("AGB_RUNTIME")
        env.pop("AGB_KERNELS")
        env["GGML_AGX_FIXED_GEMM"] = "1"
    elif stage in ("unlimited", "original", "ordered"):
        env.pop("GGML_AGX_LIMIT_HC")
        if stage != "unlimited":
            env.pop("GGML_AGX_JOIN_SHARED_GATE")
        if stage == "original":
            env.pop("GGML_AGX_STABLE_TOPK")
    elif stage == "guard":
        env.pop("GGML_AGX_JOIN_SHARED_GATE")
    elif stage != "candidate":
        raise ValueError(stage)
    return mode, env


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--label", required=True)
    extra = ap.add_mutually_exclusive_group()
    extra.add_argument("--isolate", action="store_true", help="also vary one graph setting or placement at a time")
    extra.add_argument("--ownership", action="store_true",
                       help="compare native, fixed native and Blood allocations while retaining CPU experts")
    ap.add_argument("--base", choices=["system", "matched"], default="system",
                    help="compare with the installed package or the matched private CPU-expert control")
    args = ap.parse_args()
    if not args.label or args.label in (".", "..") or Path(args.label).name != args.label:
        ap.error("Use a single directory name.")
    if os.environ.get("GGML_AGX_AURORA27") != "1":
        ap.error("Use the Aurora 27 environment for the current system package.")
    root = lab / "logs" / args.label
    root.mkdir(parents=True, exist_ok=True)
    prompts = []
    for suite in ("coding", "knowledge_work"):
        data = json.loads((lab / "spec" / (suite + ".json")).read_text())
        if len(data) < 10:
            ap.error("Run prepare_suites.py for ten examples of each text suite.")
        prompts += [msg["content"] for row in data[:10] for msg in row["messages"] if msg["role"] == "user"]
    raw = "\n\n".join(prompts).encode()
    context, chunks = 512, 16
    with tempfile.TemporaryDirectory(dir=lab) as tmp:
        stimulus = Path(tmp) / "input.txt"
        stimulus.write_bytes(raw)
        scores = Path(tmp) / "logits.bin"
        reports = []
        stages = []
        if args.isolate:
            stages = ["native", "original", "ordered", "unlimited", "guard", "matched"]
        if args.ownership:
            stages = ["native", "fixed", "runtime", "original"]
        for stage in ["base", "repeat", *stages, "candidate"]:
            mode, env = configuration(args.base if stage in ("base", "repeat") else stage)
            cmd = ["llama-perplexity", "--offline", "-m", env["QWEN"], "-ngl", "99", "-fa", "on",
                   "-t", "11", "--cpu-mask", "0xffe0", "--cpu-strict", "1", "-ctk", "f16", "-ctv", "f16",
                   "-c", str(context), "-b", str(context), "-ub", str(context), "--chunks", str(chunks)]
            if stage == "base":
                cmd += ["-f", stimulus, "--save-all-logits", scores]
            else:
                cmd += ["--kl-divergence", "--kl-divergence-base", scores]
            log = root / f"{stage}.log"
            with log.open("w") as out:
                rc = guarded(cmd, env, out, subprocess.STDOUT, 360)
            if rc:
                raise SystemExit(f"llama-perplexity failed ({rc}), see {log}")
            check_server_log(log)
            if stage == "base":
                with scores.open("rb") as stream:
                    header = struct.unpack("<8sIII", stream.read(20))
                    if header != (b"_logits_", context, 248320, chunks):
                        raise ValueError(f"Unexpected logit header {header}")
                    tokens = stream.read(context * chunks * 4)
                fingerprint = hashlib.sha256(tokens).hexdigest()
                print(f"{chunks} chunks, {scores.stat().st_size} bytes")
                continue
            result = measure(log.read_text(errors="replace"))
            row = dict(model="qwen", mesa=27, mode=mode, stage=stage, build=env["AGB_BUILD_ID"][:12],
                       baseline=args.base, fixed=env.get("GGML_AGX_FIXED_GEMM", env.get("AGB_RUNTIME", "0")),
                       stable=env.get("GGML_AGX_STABLE_TOPK", "0"),
                       limit_hc=env.get("GGML_AGX_LIMIT_HC", "0"), join=env.get("GGML_AGX_JOIN_SHARED_GATE", "0"),
                       context=context, chunks=chunks, positions=chunks * (context // 2 - 1),
                       input_sha256=hashlib.sha256(raw).hexdigest(), tokens_sha256=fingerprint, **result)
            print(stage, result)
            reports.append(row)
        save_result(root / "distribution.json", reports)


if __name__ == "__main__":
    main()
