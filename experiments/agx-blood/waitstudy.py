#!/usr/bin/env python3
"""Alternate waits on the same loaded Qwen UD model. No production hooks."""
import argparse
import hashlib
import json
import mmap
from pathlib import Path
import statistics
import subprocess
import tempfile

import build
from chat import settings
from server import lab, ple, models, request, session


# This selector exists only in the temporary test backend. No new sync or
# GPU command can be supplied through it. A single byte selects the wait
# policy. Only change it between completed HTTP requests.
selector = """
#include "bridge.h"
#include <cstdlib>
#include <fcntl.h>
#include <sys/mman.h>
#include <unistd.h>

static unsigned study_policy() {
    static const unsigned char *mode = [] {
        const char *path = std::getenv("AGB_STUDY_FILE");
        if (!path) std::abort();
        int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        if (fd < 0) std::abort();
        void *byte = mmap(nullptr, 1, PROT_READ, MAP_SHARED, fd, 0);
        close(fd);
        if (byte == MAP_FAILED) std::abort();
        return static_cast<const unsigned char *>(byte);
    }();
    return __atomic_load_n(mode, __ATOMIC_ACQUIRE);
}
"""


def overlay(directory, budgets):
    build.require_build()
    src = build.local / "agx-cdm.cpp"
    body = src.read_text()
    if body.count("!agb::stock_wait") != 1:
        raise ValueError("Review the wait selector against the current command stream")
    body = body.replace("!agb::stock_wait", "study_policy() != 1")
    extra = ""
    if budgets:
        if body.count("const int rc = agb::wait(") != 1:
            raise ValueError("Review the event wait against the current command stream")
        choices = ", ".join(str(n) for n in budgets)
        extra = """
static int study_wait(uint64_t dev, uint64_t point, uint64_t estimate) {
    constexpr unsigned us[] = {""" + choices + """};
    const unsigned policy = study_policy();
    if (policy == 0) return agb_wait(dev, point, estimate);
    if (policy < 2 || policy - 2 >= sizeof(us) / sizeof(us[0])) std::abort();
    return agb_wait_event(dev, point, estimate, us[policy - 2]);
}
"""
        body = body.replace("const int rc = agb::wait(", "const int rc = study_wait(")
    path = directory / src.name
    path.write_text(selector + extra + body)
    obj = directory / (src.name + ".o")
    build.run([build.cc, *build.cflags, "-c", path, "-o", obj])
    objects = sorted(build.local.glob("*.cpp.o"))
    if not any(item.name == obj.name for item in objects):
        raise FileNotFoundError(obj.name)
    build.backend_link([obj if item.name == obj.name else item for item in objects], dest=directory)
    return hashlib.sha256((directory / "libggml-agx.so.1").read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--tokens", type=int, default=512)
    ap.add_argument("--label", default="waitstudy")
    ap.add_argument("--clamp", type=int, default=0,
                    help="also try a minimum scheduler utilization hint (1–1024) on this server only")
    ap.add_argument("--event-us", type=int, nargs="+", default=[],
                    help="compare Blood event polling budgets, 0 for a blocking control")
    args = ap.parse_args()
    if not 1 <= args.tokens <= 2048 or not 1 <= args.limit <= 10:
        ap.error("Choose 1–10 prompts and 1–2048 generated tokens")
    if not 0 <= args.clamp <= 1024:
        ap.error("Expected a scheduler utilization hint between 0 and 1024")
    if (len(set(args.event_us)) != len(args.event_us) or len(args.event_us) > 8 or
            any(not 0 <= us <= 60000 for us in args.event_us) or (args.event_us and args.clamp)):
        ap.error("Choose up to eight unique budgets from 0 to 60000 without --clamp")
    policies = ["blood", "native"]
    policies.extend(f"event-{us}" for us in args.event_us)
    if args.clamp:
        policies.append(f"blood-u{args.clamp}")
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        ap.error("Expected a single label")
    cases = json.loads((lab / "spec/coding.json").read_text())[:args.limit]
    if len(cases) != args.limit:
        ap.error("Prepare the public inputs first")
    folder = lab / "logs" / args.label
    folder.mkdir(parents=True, exist_ok=True)
    result = folder / "wait.json"
    mode, draft, env, cmd = settings("qwen", "q8", False, None)
    assert mode == "both" and draft == "q8" and "AGB_STOCK_WAIT" not in env
    rows = []
    with tempfile.TemporaryDirectory(dir=lab) as name:
        directory = Path(name)
        digest = overlay(directory, args.event_us)
        selector_file = directory / "select"
        selector_file.write_bytes(bytes(mmap.PAGESIZE))
        env.update(AGB_STUDY_FILE=str(selector_file), LD_LIBRARY_PATH=f"{directory}:" + env["LD_LIBRARY_PATH"])
        with selector_file.open("r+b") as f, mmap.mmap(f.fileno(), 0) as view, \
                session(env, cmd, folder / "wait.log") as (path, startup, meter):
            warm = ple.warm(models["qwen"])
            print(f"Startup {startup:.2f}s, sequential PLE read {warm['seconds']:.2f}s", flush=True)

            def generate(case, tokens):
                return request(path, "/v1/chat/completions",
                               dict(messages=case["messages"], max_tokens=tokens, temperature=0, seed=42,
                                    cache_prompt=False, stream=False))

            # Compile shaders and pay first-touch costs outside both samples.
            generate(cases[0], 32)
            for index, case in enumerate(cases):
                # Cycle the order and reverse on alternate blocks, so six
                # prompts visit all permutations of a three-policy study.
                direction = -1 if (index // len(policies)) % 2 else 1
                for step in range(len(policies)):
                    pid = (index + direction * step) % len(policies)
                    policy = policies[pid]
                    if args.clamp:
                        # Only the benchmark's private child. All threads die
                        # with the session, no system settings are changed.
                        minimum = args.clamp if pid == 2 else 0
                        subprocess.run(["uclampset", "-m", str(minimum), "-a", "-p", meter.proc.name],
                                       stdout=subprocess.DEVNULL, check=True)
                        sched = (meter.proc / "sched").read_text().splitlines()
                        effective = next(int(line.split()[-1]) for line in sched
                                         if line.startswith("effective uclamp.min "))
                        if effective != minimum:
                            raise RuntimeError("Scheduler hint did not take effect")
                    view[0] = pid if args.event_us else int(policy == "native")
                    before = meter.read()
                    data = generate(case, args.tokens)
                    usage = meter.finish(before)
                    msg = data["choices"][0]["message"]
                    sha = hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).hexdigest()
                    t = data["timings"]
                    if not t.get("draft_n") or t.get("cache_n", 0):
                        raise RuntimeError("Draft inactive or unexpected prompt reuse")
                    row = dict(sample=case["id"], step=step + 1, policy=policy,
                               pp=t["prompt_n"], tg=t["predicted_n"], ts=round(t["predicted_per_second"], 4),
                               decode_ms=t["predicted_ms"], accepted=t["draft_n_accepted"], draft_n=t["draft_n"],
                               reads=usage["read_bytes"], faults=usage["major_faults"], cpu_s=usage["server_cpu_s"],
                               elapsed_s=round(usage["interval_s"], 5), other_cores=round(usage["other_cpu_cores"], 4),
                               busy=usage["gpu_busy_fraction"], sha256=sha)
                    print(index + 1, row["policy"], row["ts"], "t/s", row["cpu_s"], "CPU seconds", sha[:10],
                          flush=True)
                    rows.append(row)
                    result.write_text(json.dumps(dict(backend=digest, build=env["AGB_BUILD_ID"],
                        mesa=27 if env.get("GGML_AGX_AURORA27") else 26, startup_s=startup,
                        warm=warm, cap=args.tokens, rows=rows), indent=2) + "\n")
    for key in policies:
        subset = [r for r in rows if r["policy"] == key]
        avg = statistics.mean(r["ts"] for r in subset)
        cores = sum(r["cpu_s"] for r in subset) / sum(r["elapsed_s"] for r in subset)
        print(f"{key} mean decode {avg:.2f} t/s, scheduled CPU {cores:.3f} cores")
    matches = sum(len({r["sha256"] for r in rows if r["sample"] == case["id"]}) == 1 for case in cases)
    print(f"Identical responses {matches}/{args.limit}")
    if matches != args.limit:
        raise SystemExit("Wait policies produced different outputs. Inspect individual rows.")


if __name__ == "__main__":
    main()
