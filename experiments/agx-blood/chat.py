#!/usr/bin/env python3
"""Run interactive local inference or answer one prompt through a private Unix socket."""
import argparse
import os
from pathlib import Path
import shlex
import sys
import tempfile
import time

from server import (command, draft_for, drafts, effort_options, efforts, environment, event_wait,
                    models, parameters, ple, request, session)


def settings(key, selected, baseline, local_ple, native_wait=False, cache_prompt=False, effort="default",
             *, ctx=8192, kv="f16", lookup=None, fixed_draft=False, draft_sampling="greedy", sampling="greedy"):
    effort_args = effort_options(key, effort)
    if ctx <= 0 or kv not in ("f16", "q8_0"):
        raise ValueError("Use a positive context size and f16 or q8_0 KV.")
    if not models[key].is_file():
        raise ValueError(f"Missing model {models[key]}")
    if selected == "auto":
        selected = "q8" if key != "muse" and draft_for(key, "q8").is_file() else "off"
    if lookup is not None and (selected != "ngram" or not 1 <= lookup <= 1024):
        raise ValueError("--lookup requires --draft ngram and a width from 1 to 1024.")
    if (fixed_draft or draft_sampling != "greedy") and selected in ("off", "ngram"):
        raise ValueError("--fixed-draft and --draft-sampling probabilistic require an MTP head.")
    if draft_sampling == "probabilistic" and sampling != "model":
        raise ValueError("Probabilistic drafting requires --sampling model.")
    if key == "muse" and selected not in ("off", "ngram"):
        raise ValueError("Muse supports --draft off and --draft ngram.")
    if selected == "embedded" and key != "qwen":
        raise ValueError("Only Qwen UD includes an embedded draft head.")
    if selected in drafts and not draft_for(key, selected).is_file():
        raise ValueError(f"Missing draft head {draft_for(key, selected)}")
    if local_ple and key not in ("q8", "q4"):
        raise ValueError("Only the two archived models can use --local-ple.")
    if local_ple is None and key in ("q8", "q4"):
        try:
            ple.verified_local(key)
        except (OSError, ValueError, KeyError) as exc:
            print(f"Using the model's original embedding. {exc}", file=sys.stderr)
        else:
            local_ple = True
    if baseline:
        mode = "system" if os.environ.get("GGML_AGX_AURORA27") == "1" else "installed"
    elif key == "qwen":
        mode = "draft" if selected == "embedded" else "both"
    elif key == "muse" and os.environ.get("GGML_AGX_AURORA27") != "1":
        mode = "both"
    else:
        mode = "runtime"
    env = environment(mode)
    if key == "qwen" and not baseline:
        if env.get("GGML_AGX_AURORA27") == "1":
            env.update(GGML_AGX_W4_FUSE="63", GGML_AGX_LIMIT_HC="1", GGML_AGX_JOIN_SHARED_GATE="1",
                       GGML_AGX_PAIR_Q5="1", GGML_AGX_GROUP_EXPERTS="1", GGML_AGX_Q4_OVERLAP="1")
        else:
            env["GGML_AGX_W4_FUSE"] = "42"
    if native_wait and not baseline:
        env["AGB_STOCK_WAIT"] = "1"
    if not baseline and key != "muse":
        env["GGML_AGX_STABLE_TOPK"] = "1"
    # Keep the Qwen target, draft, worker placement and batch sizes
    # constant when switching to the installed backend.
    ubatch = 512 if key == "muse" else 2048
    depth = (lookup or 4) if selected == "ngram" else int(selected != "off")
    cmd = command(key, depth=depth, draft=selected, local_ple=local_ple, ctx=ctx, kv=kv,
                  ubatch=ubatch, pin_workers=key == "qwen", cache_prompt=cache_prompt)
    if fixed_draft:
        env["GGML_AGX_MTP_ADAPTIVE"] = "0"
    if draft_sampling == "probabilistic":
        cmd += ["--spec-draft-sampling", draft_sampling]
    cmd += effort_args
    return mode, selected, env, cmd


def answer(path, messages, prompt, cap, stream, cache_prompt=False, sampling=None):
    ctx = [*messages, {"role": "user", "content": prompt}]
    if sampling is None:
        sampling = dict(temperature=0, seed=42)
    visible = None

    def emit(delta):
        nonlocal visible
        if visible is None and delta.strip():
            visible = time.perf_counter() - start
        print(delta, end="", flush=True)

    start = time.perf_counter()
    reply = request(path, "/v1/chat/completions",
                    {"messages": ctx, "max_tokens": cap, **sampling,
                     "cache_prompt": bool(messages) and cache_prompt, "stream": stream}, timeout=600,
                    on_delta=emit if stream else None)
    elapsed = time.perf_counter() - start
    choice = reply["choices"][0]
    assistant = choice["message"]
    text = assistant.get("content")
    if text:
        print("" if stream else text, flush=True)
        if choice["finish_reason"] == "length":
            print("The reply reached the token limit and may be incomplete.", file=sys.stderr)
    else:
        hint = " Try --effort low or a higher --tokens cap." if choice["finish_reason"] == "length" else ""
        print(f"No final text returned (finish reason {choice['finish_reason']}).{hint}", file=sys.stderr)
    t = reply["timings"]
    n, accepted = t.get("draft_n", 0), t.get("draft_n_accepted", 0)
    rate = f"{accepted}/{n} draft tokens accepted" if n else "no drafting"
    cached = t.get("cache_n", 0)
    prefix = f"{cached} prompt tokens reused, " if cached else ""
    prompt_time = f"{t['prompt_ms'] * .001:.2f} s prompt, " if "prompt_ms" in t else ""
    first = f", first answer text in {visible:.2f} s" if visible is not None else ""
    overall = f", {t['predicted_n']/elapsed:.1f} t/s including prompt" if elapsed > 0 else ""
    print(f"{prefix}{prompt_time}{t['predicted_n']} generated tokens at {t['predicted_per_second']:.1f} t/s"
          f"{overall}{first}, {rate}", file=sys.stderr)
    if text:
        messages.extend([ctx[-1], {"role": "assistant", "content": text}])
    return bool(text)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("model", choices=models)
    p.add_argument("prompt", nargs="?", help="omit for interactive chat, /clear or /quit")
    p.add_argument("--draft", choices=["auto", "off", "embedded", "ngram", *drafts], default="auto",
                   help="ngram proposes continuations from repeated text, without extra weights")
    p.add_argument("--lookup", type=int, metavar="N", help="maximum proposals for --draft ngram (default 4)")
    p.add_argument("--fixed-draft", action="store_true", help="disable adaptive skipping of one-token MTP proposals")
    p.add_argument("--draft-sampling", choices=("greedy", "probabilistic"), default="greedy",
                   help="sample MTP proposals with --sampling model")
    p.add_argument("--native-wait", action="store_true", help="use native waiting with Blood ownership and submission")
    p.add_argument("--event-us", type=int, help="use Blood CPU event polling for up to N microseconds per wait")
    p.add_argument("--warm-ple", action="store_true", help="read the Qwen per-layer embedding before the first turn")
    p.add_argument("--baseline", action="store_true", help="use installed ggml-agx")
    p.add_argument("--local-ple", action=argparse.BooleanOptionalAction,
                   help="reuse the NVMe table for archived Qwen models (automatic after verification)")
    p.add_argument("--tokens", type=int, default=2048, help="generation cap, including reasoning (default 2048)")
    p.add_argument("--reasoning-budget", type=int, help="request a token limit for thinking within the output cap")
    p.add_argument("--ctx", type=int, default=8192, help="context for prompt, history and output (default 8192)")
    p.add_argument("--kv", choices=("f16", "q8_0"), default="f16", help="KV cache type (default f16)")
    p.add_argument("--effort", choices=efforts, default="default",
                   help="template effort, use low for either family, off for Qwen, medium for Muse")
    p.add_argument("--sampling", choices=("greedy", "model"), default="greedy",
                   help="greedy for benchmarks or model for the recommended sampling parameters")
    p.add_argument("--stream", action=argparse.BooleanOptionalAction, default=True,
                   help="print final-answer text as it arrives")
    p.add_argument("--cache-prompt", action=argparse.BooleanOptionalAction, default=True,
                   help="reuse the shared prefix of follow-up turns in the active chat slot")
    p.add_argument("--dry-run", action="store_true", help="show settings and flags without loading models")
    args = p.parse_args()
    if not 0 < args.tokens < args.ctx:
        p.error("Use a positive generation cap below --ctx.")
    if args.warm_ple and args.model == "muse":
        p.error("--warm-ple is for Qwen")
    try:
        reuse = args.prompt is None and args.cache_prompt
        mode, draft, env, cmd = settings(args.model, args.draft, args.baseline, args.local_ple,
                                         args.native_wait, cache_prompt=reuse, effort=args.effort, lookup=args.lookup,
                                         fixed_draft=args.fixed_draft, draft_sampling=args.draft_sampling,
                                         sampling=args.sampling, ctx=args.ctx, kv=args.kv)
        event_wait(env, args.event_us)
        sampling = parameters(args)
    except (KeyError, ValueError, OSError) as error:
        p.error(str(error))
    mesa = 27 if env.get("GGML_AGX_AURORA27") == "1" else 26
    wait = "native" if args.native_wait or args.baseline else "Blood"
    if args.event_us is not None:
        wait = f"Blood events ({args.event_us} us)" if args.event_us else "Blood blocking"
    print(f"Backend {mode}, Mesa {mesa}, {wait} wait, draft {draft}, sampling {args.sampling}, "
          f"context {args.ctx}, KV {args.kv}, "
          f"target {models[args.model].name}", file=sys.stderr)
    if not args.baseline and env.get("AGX_BUILD_VARIANT"):
        print(f"Variant {env['AGX_BUILD_VARIANT']}, build {env['AGB_BUILD_ID'][:12]}", file=sys.stderr)
    if args.dry_run:
        print(shlex.join([f"{k}={v}" for k, v in sorted(env.items())
                          if k.startswith(("AGB_", "GGML_AGX_")) or k == "LD_LIBRARY_PATH"]))
        print("Request parameters", sampling, file=sys.stderr)
        print(shlex.join(cmd + ["--host", "<private-socket>"]))
        return
    with tempfile.TemporaryDirectory(prefix="agb-chat-") as directory:
        log_path = Path(directory) / "server.log"
        try:
            with session(env, cmd, log_path) as (path, startup, _):
                if args.warm_ple:
                    result = ple.warm(models["qwen" if "--ple" in cmd else args.model])
                    startup += result["seconds"]
                    print(f"Read the Qwen embedding in {result['seconds']:.1f} s", file=sys.stderr)
                print(f"Ready in {startup:.1f} s", file=sys.stderr)
                messages = []
                if args.prompt is not None:
                    if not answer(path, messages, args.prompt, args.tokens, args.stream, sampling=sampling):
                        raise SystemExit(1)
                    return
                while True:
                    line = input("> ").strip()
                    if line == "/quit":
                        break
                    if line == "/clear":
                        messages.clear()
                    elif line:
                        try:
                            answer(path, messages, line, args.tokens, args.stream, cache_prompt=reuse, sampling=sampling)
                        except RuntimeError as error:
                            print(f"{error}  Use /clear to reset the chat.", file=sys.stderr)
        except (EOFError, KeyboardInterrupt):
            return
        except (RuntimeError, TimeoutError, OSError) as exc:
            if log_path.exists():
                print("\n".join(log_path.read_text(errors="replace").splitlines()[-8:]), file=sys.stderr)
            raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
