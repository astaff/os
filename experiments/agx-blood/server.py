#!/usr/bin/env python3
"""One local llama-server, one slot and one MTP depth per run. Never publish results."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time

import ple
from run import environment, event_wait, lab, modes
from stage import auxiliary
from telemetry import Meter

archive = Path(os.environ.get("PR_DIR", "/mnt/t7/artyom/M4Max-Weights-2026-12-11/qwen4-35b-a3b"))
models = {k: Path(os.environ.get(k.upper(), "")) for k in ("q8", "q4", "qwen", "muse")}
draft_keys = {"q8": "draft", "q4": "draft4"}
drafts = {name: archive / auxiliary[key][0] for name, key in draft_keys.items()}


efforts = ("default", "low", "medium", "high", "xhigh", "off")


def sampling_parameters(model, effort, sampling):
    """Keep the recorded baseline greedy. See the model cards linked in README.md."""
    if sampling == "greedy":
        return dict(temperature=0, seed=42)
    if sampling != "model":
        raise ValueError(f"Unknown sampling mode {sampling}")
    # llama-server calls the repetition penalty repeat_penalty. Disable its
    # extra min-p filter when the model card specifies only top-k and top-p.
    if model == "muse":
        return dict(temperature=1.0, top_p=0.95, top_k=64, min_p=0.0, seed=42)
    thinking = effort != "off"
    return dict(temperature=1.0 if thinking else 0.7, top_p=0.95 if thinking else 0.80,
                top_k=20, min_p=0.0, presence_penalty=0.0 if thinking else 1.5,
                repeat_penalty=1.0, seed=42)


def parameters(args):
    result = sampling_parameters(args.model, args.effort, args.sampling)
    if args.reasoning_budget is not None:
        if args.effort == "off" or not 0 <= args.reasoning_budget < args.tokens:
            raise ValueError("Use a reasoning budget below --tokens and enable thinking.")
        result["reasoning_budget_tokens"] = args.reasoning_budget
    return result


def effort_options(key, effort):
    if effort not in efforts or (key == "muse" and effort == "off") or (key != "muse" and effort == "medium"):
        raise ValueError(f"The {key} chat template does not support effort {effort}.")
    # The Qwen template rejects off with its default enable_thinking=true.
    args = ["--reasoning", "off"] if effort == "off" else []
    return args + (["--reasoning-effort", effort] if effort != "default" else [])


def auxiliary_for(model, key):
    name, size, _ = auxiliary[key]
    if model == "qwen" and models[model].name:
        local = models[model].with_name(name)
        if local.is_file() and local.stat().st_size == size:
            return local
    return archive / name


def draft_for(model, draft):
    return auxiliary_for(model, draft_keys[draft])


class UnixClient(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


def collect_stream(response, on_delta):
    """Collect one llama-server chat response. Only stream final-answer text."""
    content = []
    timings = finish = None
    for line in response:
        if not line.startswith(b"data:"):
            continue
        body = line[5:].strip()
        if body == b"[DONE]":
            break
        event = json.loads(body)
        if "error" in event:
            raise RuntimeError(f"Generation failed. {event['error']}")
        if "timings" in event:
            timings = event["timings"]
        for choice in event.get("choices", []):
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            text = choice.get("delta", {}).get("content")
            if text:
                content.append(text)
                on_delta(text)
    if not timings or not finish:
        raise RuntimeError("Server closed the stream before returning the final timings.")
    return {"choices": [{"message": {"content": "".join(content)}, "finish_reason": finish}], "timings": timings}


def request(path, endpoint, data=None, timeout=180, on_delta=None):
    conn = UnixClient(str(path), timeout=timeout)
    try:
        conn.request("GET" if data is None else "POST", endpoint,
                     None if data is None else json.dumps(data).encode(), {"Host": "localhost", "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status == 200 and on_delta is not None:
            return collect_stream(response, on_delta)
        raw = response.read()
        if response.status == 503 and data is None:
            return None
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status} {raw[:240]}")
        return json.loads(raw)
    finally:
        conn.close()


# A failed draft can fall back and still produce a successful HTTP response.
# Check the server's severity field, not unstructured words in request text.
error_line = re.compile(r"^(?:[0-9]+(?:[.:][0-9]+)+\s+E\s+|\[ggml-agx ERROR\])")


def check_server_log(path):
    with path.open(errors="replace") as stream:
        for num, line in enumerate(stream, 1):
            if error_line.match(line):
                raise RuntimeError(f"Server reported an error at {path.name} line {num}. "
                                   "Discard this measurement.")


def save_result(path, result):
    pending = path.with_suffix(".json.tmp")
    pending.write_text(json.dumps(result, indent=2) + "\n")
    pending.replace(path)


@contextmanager
def session(env, cmd, log_path):
    lock = Path.home() / "memo/results/benchmark.lock"
    if not lock.parent.is_dir():
        lock = lab / "benchmark.lock"
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    with lock.open("a") as guard, tempfile.TemporaryDirectory(dir="/tmp", prefix="agb-") as tmp, \
            log_path.open("w") as log:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Waiting for the current local GPU run to finish.", file=sys.stderr, flush=True)
            fcntl.flock(guard, fcntl.LOCK_EX)
        path = Path(tmp) / "llama.sock"
        start = time.monotonic()
        # The server has its own session, so a killed benchmark parent
        # would otherwise leave the model resident after the lock drops.
        process = subprocess.Popen(["setpriv", "--pdeathsig", "TERM", "taskset", "-c",
                                    env.get("AGX_CPUS", "0,5-15"), *cmd, "--host", str(path)],
                                   env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            while time.monotonic() - start < 420:
                if process.poll() is not None:
                    raise RuntimeError(f"server exited with {process.returncode}, see {log.name}")
                if path.exists():
                    try:
                        if request(path, "/health", timeout=5):
                            break
                    except (ConnectionError, TimeoutError):
                        pass
                time.sleep(0.25)
            else:
                raise TimeoutError(f"server did not become ready, see {log.name}")
            startup = time.monotonic() - start
            yield path, startup, Meter(process.pid)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        if process.returncode not in (0, -signal.SIGTERM):
            raise RuntimeError(f"server shutdown status {process.returncode}")
        check_server_log(log_path)


def timed_request(path, data):
    """Elapsed wall time and first non-whitespace final content for one request."""
    visible = None

    def emit(delta):
        nonlocal visible
        if visible is None and delta.strip():
            visible = time.monotonic() - start

    start = time.monotonic()
    reply = request(path, "/v1/chat/completions", data, timeout=600, on_delta=emit if data["stream"] else None)
    return reply, time.monotonic() - start, visible


def run_server(args, folder, name, env, cmd, samples):
    sampling = parameters(args)
    destination = folder / (name + ".json")
    result = dict(completed=False)
    with session(env, cmd, folder / (name + ".log")) as (path, startup, meter):
        save_result(destination, result)
        print(f"{name} ready in {startup:.1f}s", flush=True)
        warmed = None
        rows = []
        totals = {}
        for suite, cases in samples.items():
            if suite == "warmup-ple":
                warmed = ple.warm(models["qwen" if args.local_ple else args.model])
                print("PLE cache", warmed, flush=True)
                continue
            rates = []
            for i, case in enumerate(cases):
                data = {"messages": case["messages"], "max_tokens": 16 if suite == "warmup" else args.tokens,
                        **sampling, "cache_prompt": False, "stream": args.stream}
                before = meter.read()
                reply, elapsed, visible = timed_request(path, data)
                usage = meter.finish(before)
                reads = usage.pop("read_bytes")
                timings = reply["timings"]
                drafted = int(timings.get("draft_n") or 0)
                accepted = int(timings.get("draft_n_accepted") or 0)
                if not args.depth and drafted:
                    raise RuntimeError("draft detected in baseline")
                if suite == "warmup":
                    continue
                if args.depth and args.draft != "ngram" and not drafted and timings["predicted_n"] > 8:
                    raise RuntimeError("requested MTP was inactive")
                if timings.get("cache_n", 0) > 0:
                    raise RuntimeError("prompt cache hit")
                choice = reply["choices"][0]
                digest = hashlib.sha256(json.dumps(choice["message"], sort_keys=True).encode()).hexdigest()
                input_digest = hashlib.sha256(json.dumps(case["messages"], sort_keys=True).encode()).hexdigest()
                rate = timings["predicted_per_second"]
                rates.append(rate)
                rows.append(dict(suite=suite, id=case["id"], read_bytes=reads, elapsed=elapsed, timing=timings, usage=usage,
                                 finish=choice["finish_reason"], input_sha256=input_digest, response_sha256=digest,
                                 first_answer_s=visible,
                                 answer_chars=len((choice["message"].get("content") or "").strip())))
                print(f"{suite} {i+1}  pp{timings['prompt_n']}  tg{timings['predicted_n']}  "
                      f"{rate:.2f} t/s  accepted {accepted}/{drafted}  disk {reads / (1 << 20):.1f} MiB  "
                      f"other CPU {usage['other_cpu_cores']:.2f} cores", flush=True)
                result = dict(completed=False, mode=args.mode, model=args.model, draft=args.draft if args.depth else None,
                              dmax=args.depth, tokens=args.tokens, server=cmd, startup_s=startup, warm_ple=warmed, samples=rows,
                              sampling=args.sampling, parameters=sampling, stream=args.stream,
                              icd=str(Path(env["VK_DRIVER_FILES"]).resolve()),
                              cpu_mask=env.get("AGX_CPUS", "0,5-15"),
                              environment={k: v for k, v in env.items() if k.startswith(("AGB_", "GGML_AGX_", "HK_TIER0_"))},
                              w4_mask=env.get("GGML_AGX_W4_FUSE", "default"), summary=totals)
                save_result(destination, result)
            if rates:
                totals[suite] = statistics.mean(rates)
                print(f"{suite} mean {totals[suite]:.2f} t/s", flush=True)
    if not rows:
        raise RuntimeError("No timed requests completed")
    result["completed"] = True
    save_result(destination, result)


def command(model, *, depth=0, draft="q8", ctx=8192, kv="f16", ubatch=512, local_ple=False,
            pin_workers=False, lazy="auto", load_mode="auto", projector=False, cache_prompt=False):
    cache = "--cache-prompt" if cache_prompt else "--no-cache-prompt"
    cmd = ["llama-server", "--offline", "--no-webui", cache, "--cache-ram", "0",
           "-np", "1", "-c", str(ctx), "-ngl", "99", "-fa", "on", "-ctk", kv, "-ctv", kv,
           "-t", "11", "-b", "2048", "-ub", str(ubatch), "-m", str(models[model])]
    if local_ple:
        cmd += ["--ple", str(ple.verified_local(model))]
    if pin_workers:
        cmd += ["--cpu-mask", "0xffe0", "--cpu-strict", "1"]
    if lazy != "auto":
        cmd += ["--lazy-mode", lazy]
    if load_mode != "auto":
        cmd += ["--load-mode", load_mode]
    if projector:
        cmd += ["--mmproj", str(auxiliary_for(model, "vision"))]
    if depth and draft == "ngram":
        # The local ngram-simple implementation skips matches if it cannot
        # propose at least as many tokens as the lookup length.
        cmd += ["--spec-type", "ngram-simple", "--spec-ngram-simple-size-n", str(min(depth, 4)),
                "--spec-ngram-simple-size-m", str(depth), "--spec-ngram-simple-min-hits", "1"]
    elif depth:
        cmd += ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(depth), "-ngld", "99"]
        if draft != "embedded":
            cmd += ["-md", str(draft_for(model, draft))]
    else:
        cmd += ["--spec-type", "none"]
    return cmd


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=modes)
    ap.add_argument("--stream", action="store_true", help="measure time to visible final text over the chat stream")
    ap.add_argument("--model", choices=models, default="q8")
    ap.add_argument("--depth", type=int, default=1, help="maximum proposal count, zero disables drafting")
    ap.add_argument("--draft", choices=("q8", "q4", "embedded", "ngram"), default="q8",
                    help="ngram looks up four tokens (or the depth if smaller) and proposes up to --depth")
    ap.add_argument("--tokens", type=int, default=2048)
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--ctx", type=int, default=8192)
    ap.add_argument("--label", default="spec")
    ap.add_argument("--trace", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--effort", choices=efforts, default="default", help="chat template reasoning effort")
    ap.add_argument("--sampling", choices=("greedy", "model"), default="greedy")
    ap.add_argument("--reasoning-budget", type=int, help="request a token limit for thinking within the output cap")
    ap.add_argument("--draft-sampling", choices=("greedy", "probabilistic"), default="greedy",
                    help="sample MTP proposals and verify with rejection sampling")
    ap.add_argument("--pin-workers", action="store_true", help="place the 11 CPU workers on cores 5–15")
    ap.add_argument("--native-wait", action="store_true", help="keep native waits with the mixed GPU kernels")
    ap.add_argument("--event-us", type=int, help="Blood CPU event polling budget per wait, 0 for blocking")
    ap.add_argument("--with-projector", action="store_true", help="load the Q8_0 vision projector even for text tests")
    ap.add_argument("--ple", choices=("auto", "warm", "pair"), default="auto")
    ap.add_argument("--local-ple", action="store_true", help="verified local PLE shard for archived Q4_K_M or Q8_0")
    ap.add_argument("--lazy", choices=("auto", "off", "on"), default="auto", help="llama-server lazy-mode")
    ap.add_argument("--load-mode", choices=("auto", "none", "mmap"), default="auto")
    ap.add_argument("--kv", choices=("q8_0", "f16"), default="q8_0")
    ap.add_argument("--ubatch", type=int, default=512)
    ap.add_argument("--suites", nargs="+", choices=["coding", "multimodal", "knowledge_work"],
                    default=["coding", "multimodal", "knowledge_work"])
    args = ap.parse_args()
    if args.label != Path(args.label).name or args.label in ("", ".", ".."):
        ap.error("Choose one directory name as the label.")
    if not models[args.model].is_file() or args.limit < 1 or args.tokens < 1:
        ap.error("Check model path, sample count and token limit.")
    limit = 1024 if args.draft == "ngram" else 6
    if not 0 <= args.depth <= limit:
        ap.error(f"Use --depth 0 to {limit} with {args.draft}")
    if args.model == "muse" and ((args.depth and args.draft != "ngram") or
                                 args.with_projector or "multimodal" in args.suites):
        ap.error("Use Muse with --depth 0 or --draft ngram, and text suites only.")
    if args.depth and args.draft == "embedded" and args.model != "qwen":
        ap.error("Only the two-shard Qwen UD file contains the draft tensors.")
    if args.local_ple and args.model not in ("q8", "q4"):
        ap.error("Use --local-ple to override the embedding in q8 or q4.")
    if not 1 <= args.ubatch <= 2048 or args.ctx <= args.tokens:
        ap.error("Use a positive ubatch up to 2048 and a context larger than the generation cap.")
    folder = lab / "logs" / args.label
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{args.model}-server-{args.mode}-d{args.depth}" + (f"-{args.draft}" if args.depth else "")
    samples = {"warmup": [{"messages": [{"role": "user", "content": "Reply with OK."}]}]}
    for suite in args.suites:
        cases = json.loads((lab / "spec" / (suite + ".json")).read_text())
        if len(cases) < args.limit:
            ap.error("Run prepare_suites.py with at least the requested limit.")
        samples[suite] = cases[:args.limit]
    if args.ple != "auto":
        if args.model == "muse":
            ap.error("PLE is Qwen-specific.")
        base = {"warmup": samples.pop("warmup")}
        if args.ple == "pair":
            base.update({"first_" + k: v for k, v in samples.items()})
        samples = {**base, "warmup-ple": [], **samples}
    env = environment(args.mode, args.trace, args.stats)
    if args.native_wait:
        if args.mode not in ("both", "draft"):
            ap.error("Use --native-wait with both or draft. For runtime alone use stockwait.")
        env["AGB_STOCK_WAIT"] = "1"
        name += "-native-wait"
    try:
        event_wait(env, args.event_us)
    except ValueError as error:
        ap.error(str(error))
    if args.event_us is not None:
        name += f"-event-{args.event_us}"
    cmd = command(args.model, depth=args.depth, draft=args.draft, ctx=args.ctx, kv=args.kv,
                  ubatch=args.ubatch, local_ple=args.local_ple, pin_workers=args.pin_workers,
                  lazy=args.lazy, load_mode=args.load_mode, projector=args.with_projector or "multimodal" in args.suites)
    try:
        cmd += effort_options(args.model, args.effort)
    except ValueError as error:
        ap.error(str(error))
    if args.effort != "default":
        name += "-" + args.effort
    if args.sampling != "greedy":
        name += "-" + args.sampling
    if args.reasoning_budget is not None:
        try:
            parameters(args)
        except ValueError as error:
            ap.error(str(error))
        name += f"-budget{args.reasoning_budget}"
    if args.draft_sampling == "probabilistic":
        if args.sampling == "greedy" or not args.depth or args.draft == "ngram":
            ap.error("Probabilistic proposals need both a sampled target and an MTP draft.")
        cmd += ["--spec-draft-sampling", args.draft_sampling]
        name += "-" + args.draft_sampling
    if args.stream:
        name += "-stream"
    run_server(args, folder, name, env, cmd, samples)


if __name__ == "__main__":
    main()
