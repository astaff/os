#!/usr/bin/env python3
"""Measure the effect of replay width on exactly the same tokens and scores."""
import argparse
import json
import math
import os
from pathlib import Path
import re

from parity import cases, value
from run import environment, guarded, lab, reference_info
from server import check_server_log, save_result


def measure(cmd, target, reference, env, width, steps, tag):
    # Do not change run.py's ordinary same-width reference checks. Only this
    # diagnostic deliberately replays the width-one dump at other widths.
    replay = list(cmd)
    replay[replay.index("--batch-m") + 1] = str(width)
    replay.extend(["--compare-logits", str(reference), "--quiet-ok", "--strict-global"])
    log = target.with_suffix(".log")
    with target.open("w") as out, log.open("w") as err:
        rc = guarded(replay, env, out, err, 360)
    check_server_log(log)
    report = target.read_text()
    fields = {k: int(v) for k, v in re.findall(r"(prompt_tokens|n_tokens|batch_m|n_vocab)=(\d+)", report)}
    verdict = value("verdict", report, str)
    if (rc not in (0, 1) or verdict not in ("PASS", "FAIL") or (rc == 0) != (verdict == "PASS") or
            fields.get("batch_m") != width or fields.get("n_tokens") != steps or len(fields) != 4):
        raise RuntimeError(f"Invalid comparator result {rc}, see {target}")
    row = dict(**tag, **fields, verdict=verdict, max_diff=value("worst_max_diff", report),
               mean_diff=value("worst_mean_diff", report), p99_diff=value("worst_p99_diff", report),
               mismatches=value("argmax_mismatch", report, int))
    if not all(math.isfinite(row[k]) for k in ("max_diff", "mean_diff", "p99_diff", "mismatches")):
        raise RuntimeError(f"Non-finite scores in {target}")
    if width == 1 and (rc or row["mismatches"] or not re.search(r"worst_max_diff\s*:\s*0\.0+ \(at t=-1,", report)):
        raise RuntimeError(f"The width-one control changed. See {target}")
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("model", choices=["muse", "qwen"])
    ap.add_argument("--reference", required=True, help="width-one dump directory from parity.py --cases decode")
    ap.add_argument("--label", required=True)
    args = ap.parse_args()
    if not args.label or args.label in (".", "..", args.reference) or Path(args.label).name != args.label:
        ap.error("Use a single output label different from the reference")
    if args.model == "qwen":
        args.reference_mode = "control"
        if os.getenv("GGML_AGX_AURORA27") != "1":
            ap.error("This Qwen experiment uses the Aurora 27 driver")
        os.environ.update(GGML_AGX_STABLE_TOPK="1", GGML_AGX_FIXED_GEMM="1", GGML_AGX_W4_FUSE="63",
                          GGML_AGX_LIMIT_HC="1", GGML_AGX_JOIN_SHARED_GATE="1", GGML_AGX_PAIR_Q5="1",
                          GGML_AGX_GROUP_EXPERTS="1", GGML_AGX_Q4_OVERLAP="1")
    else:
        args.reference_mode = "installed"
    _, n, args.prompt = cases["decode"]
    cmd = ["llama-agx-logit-parity", "-m", os.environ[args.model.upper()], "-ngl", "99", "-fa", "on",
           "-b", "2048", "-ub", "2048", "--kv-type", "f16", "-c", "8192",
           "--batch-m", "1", "--n-tokens", str(n)]
    folder = lab / "logs" / args.label
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for mode in (args.reference_mode, "both"):
        env = environment(mode)
        ref, info = reference_info(args.reference, args.model, f"-m1-n{n}", cmd, args, env)
        tag = dict(model=args.model, mode=mode, build=env.get("AGB_BUILD_ID", mode)[:12],
                   mesa=27 if env.get("GGML_AGX_AURORA27") else 26, reference=args.reference,
                   reference_sha256=info["sha256"])
        for width in range(1, 6 if args.model == "muse" else 5):
            dst = folder / f"{args.model}-{mode}-m{width}.txt"
            row = measure(cmd, dst, ref, env, width, n, tag)
            print(dst.stem, row["verdict"], row["max_diff"], row["mismatches"], flush=True)
            rows.append(row)
    save_result(folder / f"{args.model}-chunks.json", rows)


if __name__ == "__main__":
    main()

