#!/usr/bin/env python3
"""Short, objectively scored responses on fixed synthetic inputs."""
import argparse
import hashlib
from pathlib import Path
import random

from chat import settings
from server import event_wait, lab, models, ple, save_result, session, timed_request


def cases():
    """One answer per item. Regenerate the dataset without downloading anything."""
    for i, length in enumerate((24, 60, 112, 190, 235, 334, 442, 860)):
        rng = random.Random(1250 + i)
        keys = rng.sample(range(100, 1000), length)
        values = rng.sample(range(1000, 10000), length)
        offset = (1, length // 2, length - 3, length // 4)[i % 4]
        lines = "".join(f"{k},{v}\n" for k, v in zip(keys, values))
        prompt = ("Find the bin number in this CSV. Each ticket occurs once.\n"
                  f"ticket,bin\n{lines}Which bin contains ticket {keys[offset]}? "
                  "Reply with the four digits only.")
        yield "lookup", i, prompt, str(values[offset])

        data = rng.sample(range(1, 14), 5)
        start = rng.randrange(1, 7)
        x = start
        for n in data:
            x += n if n % 2 else 1
        prompt = ("What does this Python program print? Reply with only the integer.\n"
                  f"x = {start}\nfor n in {data}:\n    x += n if n % 2 else 1\nprint(x)")
        yield "trace", i, prompt, str(x)

        names = list("ABCDEFGH")
        ram = [8, 12, 16, 24, 32, 48, 64, 96]
        rng.shuffle(ram)
        prices = rng.sample(range(110, 900), len(names))
        need = (16, 24, 32, 48)[i % 4]
        rows = list(zip(names, ram, prices))
        cheapest = min((price, name) for name, capacity, price in rows if capacity >= need)[1]
        table = "".join(f"{name},{capacity},{price}\n" for name, capacity, price in rows)
        prompt = (f"Find the lowest price for at least {need} GiB of RAM. "
                  "Reply with the single letter identifying the machine, with no other text.\n"
                  f"machine,RAM_GiB,price\n{table}")
        yield "filter", i, prompt, cheapest


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def grade(reply, expected):
    choice = reply["choices"][0]
    answer = (choice["message"].get("content") or "").strip()
    return dict(answer_sha256=digest(answer), expected_sha256=digest(expected), answer_chars=len(answer),
                finish=choice["finish_reason"], correct=answer == expected and choice["finish_reason"] == "stop")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("model", choices=("qwen", "muse"))
    p.add_argument("--label", required=True)
    p.add_argument("--baseline", action="store_true")
    p.add_argument("--draft", choices=("off", "q4", "q8", "ngram"), default="off")
    p.add_argument("--reasoning-budget", type=int, help="request low effort and this many reasoning tokens")
    p.add_argument("--tokens", type=int, help="output cap including reasoning, default budget plus 64")
    p.add_argument("--event-us", type=int, help="use Blood's bounded event wait in microseconds")
    p.add_argument("--warm-ple", action="store_true", help="pre-read the Qwen embedding once before scoring")
    args = p.parse_args()
    if args.warm_ple and args.model != "qwen":
        p.error("Only Qwen has a per-layer token embedding")
    if args.label in ("", ".", "..") or Path(args.label).name != args.label:
        p.error("Supply a single directory name")
    if args.reasoning_budget is not None and not 1 <= args.reasoning_budget <= 256:
        p.error("Use 1–256 reasoning tokens to leave space for the longest table in 8,192 tokens")
    budget = args.reasoning_budget or (0 if args.model == "qwen" else 128)
    cap = args.tokens if args.tokens is not None else budget + 64
    if not budget < cap <= 384:
        p.error("Use a cap above the reasoning budget and at most 384 tokens for the longest prompt")
    effort = "low" if budget else "off"
    mode, draft, env, cmd = settings(args.model, args.draft, args.baseline, None, effort=effort)
    try:
        event_wait(env, args.event_us)
    except ValueError as exc:
        p.error(str(exc))
    args_dir = lab / "logs" / args.label
    args_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"-budget{budget}" if args.reasoning_budget else ""
    if args.tokens is not None:
        suffix += f"-cap{cap}"
    log = args_dir / f"{args.model}-{mode}-{draft}{suffix}-answers.log"
    if log.with_suffix(".json").exists():
        p.error("Completed results already exist. Choose a new label.")
    meta = dict(model=args.model, mode=mode, draft=draft, build=env.get("AGB_BUILD_ID", mode)[:12],
                mesa=27 if env.get("GGML_AGX_AURORA27") else 26, effort=effort, budget=budget, cap=cap,
                event_us=args.event_us, pre_sums=env.get("GGML_AGX_PRE_SUMS", "0"))
    result = []
    with session(env, cmd, log) as (path, _, _):
        if args.warm_ple:
            meta["warm_s"] = ple.warm(models["qwen"])["seconds"]
        for task, number, prompt, expected in cases():
            data = dict(messages=[dict(role="user", content=prompt)], stream=True, temperature=0,
                        seed=42, cache_prompt=False, max_tokens=cap)
            if budget:
                data["reasoning_budget_tokens"] = budget
            reply, elapsed, first = timed_request(path, data)
            t = reply["timings"]
            if t.get("cache_n", 0) or t["prompt_n"] + data["max_tokens"] > 8192:
                raise ValueError("Unexpected prompt reuse or context overflow")
            row = dict(**meta, task=task, number=number, prompt_sha256=digest(prompt), prompt=t["prompt_n"],
                       generated=t["predicted_n"], drafted=t.get("draft_n", 0), accepted=t.get("draft_n_accepted", 0),
                       first_answer_s=first, elapsed_s=round(elapsed, 6), **grade(reply, expected))
            print(task, number, row["prompt"], row["generated"], row["correct"], flush=True)
            result.append(row)
    save_result(log.with_suffix(".json"), result)
    print(args.model, mode, draft, sum(r["correct"] for r in result), "of", len(result))


if __name__ == "__main__":
    main()
