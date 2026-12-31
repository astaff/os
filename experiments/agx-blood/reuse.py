#!/usr/bin/env python3
"""Test reuse of the previous interactive turn in a single private server slot."""
import argparse
import hashlib
import json
from pathlib import Path
import time

from chat import settings, efforts
from server import lab, request, session


def measured(path, messages, reuse, tokens, meter):
    before = meter.read()
    start = time.perf_counter()
    reply = request(path, "/v1/chat/completions", dict(messages=messages, temperature=0, seed=42,
                    max_tokens=tokens, cache_prompt=reuse, stream=True), timeout=600, on_delta=lambda _: None)
    elapsed = time.perf_counter() - start
    usage = meter.finish(before)
    t = reply["timings"]
    text = reply["choices"][0]["message"]["content"]
    if not text:
        raise RuntimeError(f"No final text in {tokens} tokens")
    if not reuse and t["cache_n"]:
        raise RuntimeError("Prompt reuse in the control request")
    return text, dict(reuse=reuse, cached=t["cache_n"], processed=t["prompt_n"], prompt_ms=t["prompt_ms"],
                      generated=t["predicted_n"], decode_ms=t["predicted_ms"], elapsed_s=round(elapsed, 5),
                      draft_n=t.get("draft_n", 0), accepted=t.get("draft_n_accepted", 0),
                      output_sha256=hashlib.sha256(text.encode()).hexdigest(),
                      client_resident_bytes=usage["client_resident_bytes"], server_cpu_s=usage["server_cpu_s"])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("model", choices=["qwen", "muse"])
    p.add_argument("--label", default="turns")
    p.add_argument("--tokens", type=int, default=384)
    p.add_argument("--tasks", type=int, default=64, help="length of the numbered task list")
    p.add_argument("--ctx", type=int, default=8192)
    p.add_argument("--kv", choices=("f16", "q8_0"), default="f16")
    p.add_argument("--effort", choices=efforts, default="default")
    p.add_argument("--draft", choices=("auto", "off", "ngram", "q8", "q4", "embedded"), default="auto")
    args = p.parse_args()
    if Path(args.label).name != args.label or args.label in ("", ".", "..") or not 1 <= args.tokens <= 2048:
        p.error("Use a single label and 1–2048 tokens")
    if args.tasks < 64 or args.tasks >= args.ctx or args.tokens >= args.ctx:
        p.error("Provide at least 64 tasks. The task and output counts must each be below --ctx.")
    mode, draft, env, cmd = settings(args.model, args.draft, False, None, cache_prompt=True,
                                      effort=args.effort, ctx=args.ctx, kv=args.kv)
    dest = lab / "logs" / args.label
    dest.mkdir(parents=True, exist_ok=True)
    log = dest / f"{args.model}-turns.log"
    transcript = "".join(f"Task {i} writes slot {i % 3}, signals {i}, waits for {i}, reads slot {i % 3}.\n"
                         for i in range(1, args.tasks + 1))
    history = [dict(role="user", content="Read this list and remember it. Reply only with OK.\n" + transcript)]
    meta = dict(model=args.model, mode=mode, draft=draft, build=env["AGB_BUILD_ID"][:12],
                mesa=27 if env.get("GGML_AGX_AURORA27") else 26, effort=args.effort,
                context=args.ctx, kv=args.kv, tasks=args.tasks)
    with session(env, cmd, log) as (path, _, meter):
        text, first = measured(path, history, False, args.tokens, meter)
        rows = [dict(**meta, turn=1, correct=text.strip() == "OK", **first)]
        for i, number in enumerate((37, args.tasks - 1), 2):
            history.extend([dict(role="assistant", content=text),
                            dict(role="user", content=f"Which slot does task {number} read? Give only the number.")])
            text, warm = measured(path, history, True, args.tokens, meter)
            control, cold = measured(path, history, False, args.tokens, meter)
            if warm["cached"] + warm["processed"] != cold["processed"]:
                raise RuntimeError("Follow-up token counts differ")
            print(f"Turn {i}, {warm['cached']} cached, {warm['processed']} new, {warm['prompt_ms']:.2f} ms "
                  f"vs {cold['prompt_ms']:.2f} ms, same answer {text == control}", flush=True)
            for reply, row in ((text, warm), (control, cold)):
                rows.append(dict(**meta, turn=i, correct=reply.strip() == str(number % 3), **row))
            # Continue the actual last turn if rounding changed the completion.
            text = control
    log.with_suffix(".json").write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    main()
