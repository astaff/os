#!/usr/bin/env python3
"""Render one public SpecBench coding prompt through the same local server template."""
import argparse
import hashlib
import json
from pathlib import Path

from server import command, environment, lab, request, session

target = lab / "spec/coding1.txt"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", default="installed", choices=["installed", "both", "control"])
    p.add_argument("--repeat", type=int, default=0, help="also generate and hash 512-token completions")
    p.add_argument("--label", default="template")
    p.add_argument("--ubatch", type=int, choices=(256, 512, 1024, 2048), default=512)
    p.add_argument("--mask", type=int, choices=range(64), default=42)
    p.add_argument("--cpu-sampler", action="store_true")
    args = p.parse_args()
    if Path(args.label).name != args.label or args.label in ("", ".", "..") or args.repeat < 0:
        p.error("Invalid label or repeat count.")
    env = environment(args.mode)
    env["GGML_AGX_W4_FUSE"] = str(args.mask)
    if args.cpu_sampler:
        env["GGML_AGX_GPU_SAMPLER"] = "0"
    cmd = command("qwen", pin_workers=True, ubatch=args.ubatch)
    folder = lab / "logs" / args.label
    folder.mkdir(exist_ok=True, parents=True)
    case = json.loads((lab / "spec/coding.json").read_text())[0]
    data = {"messages": case["messages"], "max_tokens": 512, "temperature": 0,
            "seed": 42, "cache_prompt": False, "stream": False}
    with session(env, cmd, folder / (args.mode + ".log")) as (path, _, _):
        text = request(path, "/apply-template", data)["prompt"]
        if not isinstance(text, str):
            raise ValueError("Expected a text prompt")
        ids = request(path, "/tokenize", {"content": text, "add_special": True, "parse_special": True})["tokens"]
        if not ids:
            raise ValueError("Expected a nonempty prompt")
        target.write_text(text)
        print(case["id"], len(ids), "tokens", hashlib.sha256(text.encode()).hexdigest(), flush=True)
        if args.repeat:
            request(path, "/v1/chat/completions", dict(data, messages=[{"role": "user", "content": "Reply with OK."}],
                                                       max_tokens=16))
        rows = []
        for _ in range(args.repeat):
            result = request(path, "/v1/chat/completions", data)
            msg = result["choices"][0]["message"]
            sha = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).hexdigest()
            fields = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in msg.items() if isinstance(v, str)}
            rows.append(dict(digest=sha, fields=fields, timing=result["timings"],
                             sampler="cpu" if args.cpu_sampler else "auto", mode=args.mode,
                             mask=args.mask, ubatch=args.ubatch,
                             w5=env.get("GGML_AGX_W5_FUSE", "default"),
                             stable=env.get("GGML_AGX_STABLE_TOPK", "0"),
                             fixed=env.get("GGML_AGX_FIXED_GEMM", "0")))
            print(args.mode, sha, result["timings"]["predicted_per_second"], flush=True)
        (folder / (args.mode + ".json")).write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    main()
