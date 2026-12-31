#!/usr/bin/env python3
"""Compare full-vocabulary logits with the same reference tokens, shapes and options."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from run import lab, prompt

cases = {
    "short": (1, 32, prompt),
    "decode": (1, 64, "Give a loop invariant and prove termination of merge sort. Use clear pseudocode."),
    "verify": (2, 64, "Explain the difference between latency and bandwidth to a C++ programmer. "
               "Give one numerical example and include units."),
    "batch": (4, 32, "Какие варианты синхронизации подходят для общей памяти процессора и GPU? "
              "Compare the trade-offs in English."),
    # Exercise reuse of the fixed 512-token down-projection scratch area
    # during prefill. Each graph is built by llama.cpp, including routing.
    "long": (1, 32, "Review this event trace and report the first missing wait.\n" + "".join(
        f"iteration {i}: write slot {i % 3}, signal {i}, await {i if i != 34 else i - 1}, "
        f"read from slot {i % 3}.\n" for i in range(1, 49))),
}


extra = {
    "five": (5, 64, cases["decode"][2]),
    "triple": (3, 48, "How should a GPU queue handle a failed submission and a stale completion?"),
    "edge": (2, 32, "Count all page crossings, then write concise pseudocode.\n" + "".join(
        f"offset {i * 4096 - 1}, length {i + 1}.\n" for i in range(1, 44))),
    "edge4": (4, 32, "Find the invalid dependency, then explain your reasoning.\n" + "".join(
        f"write {i}, signal {i}, wait {i if i != 59 else i + 1}.\n" for i in range(1, 151))),
    "coding": (1, 512, None),
    "coding2": (2, 64, None),
    "deep": (2, 32, "Summarize the memory access pattern in this trace.\n" + "".join(
        f"Step {i}. Wait for signal {i}. Write 128 bytes to offset {128 * (i % 8)}. Read slot {i % 4}.\n"
        for i in range(1, 97))),
}


def value(pattern, content, parse=float):
    m = re.search(pattern + r"\s*:\s*([^\s]+)", content)
    return parse(m[1]) if m else None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", choices=["qwen", "muse", "q8", "q4"], default="qwen")
    ap.add_argument("--modes", nargs="+", choices=["control", "runtime", "kernels", "both", "draft", "stockwait"], default=["both"])
    ap.add_argument("--mask", help="ggml-agx W4 bitmask, same on both sides")
    ap.add_argument("--w5", type=int, choices=range(8), help="ggml-agx W5 bitmask, same on both sides")
    ap.add_argument("--stable", action="store_true", help="use private control and stable top-k on both sides")
    ap.add_argument("--join", action="store_true", help="normalize the shared gate reduction on both sides")
    ap.add_argument("--limit-hc", action="store_true", help="select checked HC fusions by token count")
    ap.add_argument("--pair", action="store_true", help="reuse Q5_K routing inputs in the mixed kernels")
    ap.add_argument("--overlap", action="store_true", help="let independent direct Q4_K projections share a wave")
    ap.add_argument("--group", action="store_true", help="group prefill work by expert on the GPU")
    ap.add_argument("--fixed", action="store_true", help="use fixed-size native GEMM scratch in the private control")
    ap.add_argument("--label", required=True)
    ap.add_argument("--reference", help="reuse the saved dumps for this earlier label")
    ap.add_argument("--system-reference", action="store_true",
                    help="compare with the installed Aurora 27 build using public graph options")
    ap.add_argument("--cases", nargs="+", choices=[*cases, *extra], default=list(cases))
    ap.add_argument("--trace", action="store_true")
    ap.add_argument("--self-check", action="store_true", help="also compare the reference to its own dump")
    ap.add_argument("--ubatch", type=int, default=2048, help="micro-batch for the f16 cases")
    ap.add_argument("--steps", type=int, help="override generated length for diagnosis")
    args = ap.parse_args()
    if not args.label or args.label in (".", "..") or Path(args.label).name != args.label:
        ap.error("label must be one directory name")
    if args.reference and (args.reference in (".", "..", args.label) or Path(args.reference).name != args.reference):
        ap.error("use a different, single reference label")
    if not 1 <= args.ubatch <= 2048 or (args.steps is not None and not 1 <= args.steps <= 512):
        ap.error("use 1–2048 for ubatch and 1–512 for steps")
    env = dict(os.environ, GGML_AGX_HAZARD_CHECK="1")
    if args.mask is not None:
        mask = int(args.mask, 0)
        if not 0 <= mask <= 63:
            ap.error("W4 mask must be in [0,63]")
        env["GGML_AGX_W4_FUSE"] = str(mask)
    else:
        env.pop("GGML_AGX_W4_FUSE", None)
    if args.w5 is not None:
        env["GGML_AGX_W5_FUSE"] = str(args.w5)
    if args.stable:
        env["GGML_AGX_STABLE_TOPK"] = "1"
    if args.join:
        env["GGML_AGX_JOIN_SHARED_GATE"] = "1"
    if args.limit_hc:
        env["GGML_AGX_LIMIT_HC"] = "1"
    if args.pair:
        env["GGML_AGX_PAIR_Q5"] = "1"
    if args.overlap:
        env["GGML_AGX_Q4_OVERLAP"] = "1"
    if args.group:
        env["GGML_AGX_GROUP_EXPERTS"] = "1"
    if args.fixed:
        env["GGML_AGX_FIXED_GEMM"] = "1"
    private = ("GGML_AGX_STABLE_TOPK", "GGML_AGX_FIXED_GEMM", "GGML_AGX_JOIN_SHARED_GATE", "GGML_AGX_LIMIT_HC")
    aurora = env.get("GGML_AGX_AURORA27") == "1"
    needs_control = any(env.get(key) == "1" for key in private)
    if args.system_reference:
        if not aurora or needs_control:
            ap.error("The system reference requires Aurora 27 without --stable, --fixed, --join or --limit-hc.")
        baseline = "system"
    else:
        baseline = "control" if aurora or needs_control else "installed"
    modes = ([baseline] if args.self_check else []) + args.modes
    if len(set(modes)) != len(modes):
        ap.error("Each comparison mode must occur only once, including the optional self-check.")
    rows = []
    for case in args.cases:
        m, n, text = (cases | extra)[case]
        if text is None:
            if args.model != "qwen" or not (lab / "spec/coding1.txt").exists():
                ap.error("For Qwen UD, run prepare_case.py after prepare_suites.py first.")
            text = (lab / "spec/coding1.txt").read_text()
        n = args.steps or n
        name = f"{args.label}-{case}"
        folder = lab / "logs" / name
        opts = ["--label", name, "--model", args.model, "--steps", str(n), "--m", str(m)]
        if case != "short":
            opts += ["--batch", "2048", "--ubatch", str(args.ubatch), "--kv", "f16", "--ctx", "8192"]
        if args.trace:
            opts.append("--trace")
        runner = [sys.executable, "-B", Path(__file__).with_name("run.py")]
        if args.reference:
            print("Reusing", args.reference, case, baseline, flush=True)
            opts += ["--reference", f"{args.reference}-{case}", "--reference-mode", baseline, "--prompt", text]
        else:
            print("Reference", name, baseline, flush=True)
            subprocess.run([*runner, "dump", baseline, *opts, "--prompt", text], env=env,
                           stdout=subprocess.DEVNULL, check=True)
        for mode in modes:
            p = subprocess.run([*runner, "compare", mode, *opts], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True)
            result_file = folder / f"{args.model}-compare-{mode}-m{m}-n{n}.txt"
            if not result_file.is_file() or (p.returncode and p.stderr.strip().startswith("usage:")):
                raise RuntimeError(f"{name} could not run the comparison. {p.stderr[-400:]}")
            output = result_file.read_text()
            if "=== SUMMARY ===" not in output:
                raise RuntimeError(f"{name} failed before comparison, see {folder}\n{p.stderr[-400:]}")
            sizes = {key: int(count) for key, count in re.findall(
                r"(prompt_tokens|n_tokens|batch_m|n_ctx|n_vocab)=(\d+)", output)}
            meta = json.loads((folder / f"{args.model}-compare-{mode}-m{m}-n{n}.meta.json").read_text())
            record = dict(case=case, model=args.model, baseline=baseline, mode=mode,
                          reference=args.reference or args.label,
                          reference_build=meta.get("reference", {}).get("build"),
                          build=meta["environment"].get("AGB_BUILD_ID", "installed")[:12],
                          limit_hc=env.get("GGML_AGX_LIMIT_HC", "0"),
                          pair=env.get("GGML_AGX_PAIR_Q5", "0"), join=env.get("GGML_AGX_JOIN_SHARED_GATE", "0"),
                          fixed=env.get("GGML_AGX_FIXED_GEMM", "0"),
                          w5=env.get("GGML_AGX_W5_FUSE", "default"), stable=env.get("GGML_AGX_STABLE_TOPK", "0"),
                          pre_sums=env.get("GGML_AGX_PRE_SUMS", "0"),
                          mesa=27 if env.get("GGML_AGX_AURORA27") == "1" else 26,
                          ubatch=512 if case == "short" else args.ubatch,
                          mask=env.get("GGML_AGX_W4_FUSE", "default"), **sizes,
                          verdict=value("verdict", output, str), max_diff=value("worst_max_diff", output),
                          mean_diff=value("worst_mean_diff", output), p99_diff=value("worst_p99_diff", output),
                          mismatches=value("argmax_mismatch", output, int))
            log = result_file.with_suffix(".log").read_text(errors="replace")
            # The reference tokens are forced even if prefill would have
            # produced a different first token. Require both checks to pass.
            record["prefill_match"] = "prefill argmax differs" not in log
            if args.trace:
                for key in ("paired", "gate_joins", "direct", "grouped"):
                    count = re.search(r"^\[agb\] .*?\b" + key + r"=(\d+)", log, re.M)
                    if count:
                        record[key] = int(count[1])
            # The summary rounds to six places. The comparator keeps t=-1
            # only if no strictly positive maximum was observed.
            record["exact"] = (p.returncode == 0 and record["verdict"] == "PASS" and record["prefill_match"] and
                               bool(re.search(r"worst_max_diff\s*:\s*0\.0+ \(at t=-1,", output)) and
                               record["max_diff"] == 0 and record["mismatches"] == 0 and
                               record["batch_m"] == m and record["n_tokens"] == n)
            print(name, mode, "exact" if record["exact"] else "different", record["max_diff"],
                  "mismatches", record["mismatches"], flush=True)
            rows.append(record)
            (lab / "logs" / f"{args.label}-parity.json").write_text(json.dumps(rows, indent=2) + "\n")
    return 0 if all(row["exact"] for row in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
