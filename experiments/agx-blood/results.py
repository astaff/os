#!/usr/bin/env python3
"""Summarize local runs without exporting prompts, responses, or absolute paths."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import statistics

from build import native_cache
from run import lab
from server import check_server_log


def export(path, rows):
    if not rows:
        return
    columns = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def arg(cmd, name, default=None):
    return cmd[cmd.index(name) + 1] if name in cmd else default


def driver(icd):
    return 27 if "aurora_icd" in icd else 26


def switches(data):
    env = data.get("environment", {})
    return dict(w5=env.get("GGML_AGX_W5_FUSE", "default"),
                stable=env.get("GGML_AGX_STABLE_TOPK", "0"),
                limit_hc=env.get("GGML_AGX_LIMIT_HC", "0"),
                pair=env.get("GGML_AGX_PAIR_Q5", "0"),
                pair_dense=env.get("GGML_AGX_PAIR_DENSE", "0"),
                overlap=env.get("GGML_AGX_Q4_OVERLAP", "0"),
                group_experts=env.get("GGML_AGX_GROUP_EXPERTS", "0"),
                pre_sums=env.get("GGML_AGX_PRE_SUMS", "0"),
                join=env.get("GGML_AGX_JOIN_SHARED_GATE", "0"),
                fixed=env.get("GGML_AGX_FIXED_GEMM", "0"),
                wait=(f"event-{env['AGB_EVENT_US']}" if "AGB_EVENT_US" in env else
                      "blood" if env.get("AGB_RUNTIME") and not env.get("AGB_STOCK_WAIT") else "native"),
                async_pp=env.get("GGML_AGX_W60_ASYNC_PP", "default"))


def server(src, label, detail, summary):
    data = json.loads(src.read_text())
    if data.get("completed") is False:
        raise ValueError(f"Unfinished server test at {src.name}")
    log = src.with_suffix(".log")
    if log.is_file() or "completed" in data:
        check_server_log(log)
    cmd = data["server"]
    env = data.get("environment", {})
    common = dict(label=label, mesa=driver(data["icd"]), model=data["model"], mode=data["mode"],
                  mask=data["w4_mask"], **switches(data), depth=data["dmax"], draft=data["draft"] or "-",
                  adaptive=env.get("GGML_AGX_MTP_ADAPTIVE", "default"),
                  lookup=arg(cmd, "--spec-ngram-simple-size-n", "-"),
                  copy_limit=arg(cmd, "--spec-ngram-simple-size-m", "-"),
                  draft_sampling=(arg(cmd, "--spec-draft-sampling", "greedy")
                                  if "draft-mtp" in arg(cmd, "--spec-type", "").split(",") else "-"),
                  fuse_inject=env.get("GGML_AGX_MTP_FUSE_INJ", "default"),
                  context=arg(cmd, "-c"), kv=arg(cmd, "-ctk"), ubatch=arg(cmd, "-ub"), cap=data["tokens"],
                  effort=arg(cmd, "--reasoning-effort", "default"), sampling=data.get("sampling", "greedy"),
                  reasoning_budget=data.get("parameters", {}).get("reasoning_budget_tokens", "-"),
                  stream=data.get("stream", False),
                  ple="local" if "--ple" in cmd else "model",
                  warm_s=round(data["warm_ple"]["seconds"], 2) if data.get("warm_ple") else None,
                  lazy=arg(cmd, "--lazy-mode", "auto"),
                  load=arg(cmd, "--load-mode", "auto"), mmproj="--mmproj" in cmd,
                  workers=arg(cmd, "--cpu-mask", "auto"),
                  build=data.get("environment", {}).get("AGB_BUILD_ID", "installed")[:12],
                  hazard=data.get("environment", {}).get("GGML_AGX_HAZARD_CHECK", "0"))
    samples = data["samples"]
    for i, row in enumerate(samples):
        timing = row["timing"]
        usage = row.get("usage", {})
        detail.append(dict(**common, request=i+1, suite=row["suite"], sample=row["id"], end=row["finish"],
                           pp=timing["prompt_n"], tg=timing["predicted_n"], pp_ms=timing["prompt_ms"],
                           tg_ms=timing["predicted_ms"], rate=round(timing["predicted_per_second"], 4),
                           draft_n=timing.get("draft_n", 0), accepted=timing.get("draft_n_accepted", 0),
                           reads=row.get("read_bytes"), elapsed_s=round(row["elapsed"], 4),
                           input_sha256=row.get("input_sha256"), output_sha256=row["response_sha256"],
                           answer_chars=row.get("answer_chars"), first_answer_s=row.get("first_answer_s"),
                           interval_s=usage.get("interval_s"), server_cpu_s=usage.get("server_cpu_s"),
                           faults=usage.get("major_faults"),
                           other_cores=round(usage["other_cpu_cores"], 2) if usage else None,
                           gpu_busy=usage.get("gpu_busy_fraction"),
                           client_compute_s=usage.get("client_compute_s"),
                           client_resident_mib=round(usage["client_resident_bytes"] / (1 << 20), 2)
                           if usage.get("client_resident_bytes") is not None else None,
                           available_mib=usage.get("available_mib", [None, None])[1],
                           gpu_end_hz=usage["gpu_hz"][1] if usage else None,
                           resident_mib=round(usage["resident_bytes"][1] / (1 << 20), 1)
                           if usage.get("resident_bytes", [0, 0])[1] else None))
    suites = list(dict.fromkeys(row["suite"] for row in samples))
    for suite in suites + ["all"]:
        if suite == "all" and (len(suites) == 1 or any(x.startswith("first_") for x in suites)):
            continue
        rows = [row for row in samples if suite == "all" or row["suite"] == suite]
        rates = [row["timing"]["predicted_per_second"] for row in rows]
        def total(key):
            return sum(row["timing"].get(key, 0) for row in rows)
        sent = total("draft_n")
        accepted = total("draft_n_accepted")
        reads = (sum(row["read_bytes"] for row in rows)
                 if all("read_bytes" in row for row in rows) else None)
        item = dict(**common, suite=suite, cases=len(rows), generated=total("predicted_n"),
                    mean_ts=round(statistics.mean(rates), 3), median_ts=round(statistics.median(rates), 3),
                    pooled_ts=round(1000 * total("predicted_n") / total("predicted_ms"), 3),
                    request_ts=round(total("predicted_n") / sum(r["elapsed"] for r in rows), 3),
                    accepted=accepted, drafted=sent, acceptance=round(accepted / sent, 5) if sent else None,
                    read_mib=round(reads / (1 << 20), 2) if reads is not None else None,
                    startup_s=round(data["startup_s"], 2), prompt_tokens=total("prompt_n"),
                    prompt_s=round(total("prompt_ms") / 1000, 4),
                    generation_s=round(total("predicted_ms") / 1000, 4),
                    elapsed_s=round(sum(r["elapsed"] for r in rows), 4))
        if all("answer_chars" in row for row in rows):
            item["with_text"] = sum(row["answer_chars"] > 0 for row in rows)
            item["finished_text"] = sum(row["answer_chars"] > 0 and row["finish"] == "stop" for row in rows)
            item["answer_chars"] = sum(row["answer_chars"] for row in rows)
            visible = [row["first_answer_s"] for row in rows if row.get("first_answer_s") is not None]
            if visible:
                item["median_first_answer_s"] = round(statistics.median(visible), 4)
        if all(row.get("usage") for row in rows):
            item["server_cpu_s"] = round(sum(row["usage"]["server_cpu_s"] for row in rows), 2)
            item["server_cpu_cores"] = round(sum(row["usage"]["server_cpu_s"] for row in rows) /
                                             sum(row["usage"]["interval_s"] for row in rows), 3)
            item["major_faults"] = sum(row["usage"].get("major_faults", 0) for row in rows)
            item["max_other_cores"] = round(max(row["usage"]["other_cpu_cores"] for row in rows), 2)
            if all(row["usage"].get("client_compute_s") is not None for row in rows):
                compute = sum(r["usage"]["client_compute_s"] for r in rows)
                item["client_compute_s"] = round(compute, 4)
                item["client_fraction"] = round(compute / sum(r["usage"]["interval_s"] for r in rows), 4)
            if all(row["usage"].get("client_resident_bytes") is not None for row in rows):
                item["client_resident_mib"] = round(statistics.median(
                    r["usage"]["client_resident_bytes"] for r in rows) / (1 << 20), 2)
            if all(row["usage"].get("gpu_busy_fraction") is not None for row in rows):
                item["gpu_busy"] = round(sum(row["usage"]["gpu_busy_fraction"] * row["usage"]["interval_s"]
                                             for row in rows) / sum(row["usage"]["interval_s"] for row in rows), 4)
        summary.append(item)
        print(f"{label} {data['model']} {data['mode']} d{data['dmax']} {suite} n={len(rows)} "
              f"mean={item['mean_ts']} pooled={item['pooled_ts']} reads={item['read_mib']} MiB")


def bench(src, label, rows):
    meta = src.with_suffix(".meta.json")
    if not meta.exists():
        raise ValueError(f"Missing run metadata for {src}")
    info = json.loads(meta.read_text())
    for row in json.loads(src.read_text()):
        rates = row["samples_ts"]
        item = dict(label=label, mesa=driver(info["driver"]), model=src.name.split("-")[0],
                    mode=info["mode"], mask=info["environment"].get("GGML_AGX_W4_FUSE", "default"),
                    **switches(info), batch=row["n_batch"], ubatch=row["n_ubatch"], kv=row["type_k"], threads=row["n_threads"],
                    workers=arg(info["command"], "--cpu-mask", "auto"),
                    build=info["environment"].get("AGB_BUILD_ID", "installed")[:12],
                    pp=row["n_prompt"], tg=row["n_gen"], depth=row["n_depth"],
                    median_ts=round(statistics.median(rates), 4), samples=" ".join(map(str, rates)))
        rows.append(item)
        print(label, item["model"], item["mode"], f"pp{item['pp']} tg{item['tg']} d{item['depth']}",
              "median", item["median_ts"])


def counters(line):
    return dict(re.findall(r"(\w+)=([0-9.]+)", line))


def profile(meta, label):
    """Use only the actual prompt and verification graphs, skipping earlier warm-ups."""
    info = json.loads(meta.read_text())
    env = info["environment"]
    if env.get("GGML_AGX_STAGE_PROFILE") != "1":
        return
    base = Path(str(meta).removesuffix(".meta.json"))
    report = counters(base.with_suffix(".txt").read_text())
    size = int(report["batch_m"])
    steps = int(report["n_tokens"]) // size
    parts = base.with_suffix(".log").read_text().split("[ggml-agx STAGE_PROFILE] ")[1:]
    if len(parts) <= steps:
        raise ValueError(f"Missing stage measurements for {base}")
    for index, section in enumerate(parts[-steps - 1:]):
        lines = section.splitlines()
        spec = counters(lines[0])
        if int(spec["n_tokens"]) != (size if index else int(report["prompt_tokens"])):
            raise ValueError(f"Unexpected stage shape for {base}")
        common = dict(label=label, model=base.name.split("-")[0], mesa=driver(info["driver"]),
                      build=env["AGB_BUILD_ID"][:12], step=index, **spec)
        for line in lines[1:]:
            cols = [field.strip() for field in line.split("|")]
            if len(cols) == 5 and cols[1].isdigit() and cols[0] != "TOTAL" and int(cols[1]):
                yield dict(**common, detail=False, category=cols[0], calls=cols[1],
                           ms=cols[2], pct=cols[3].rstrip("%"))
            match = re.match(r"\s*K=(\d+)\s+N=(\d+)\s+cnt=(\d+)\s+total=\s*([\d.]+) ms"
                             r"\s+\(\s*([\d.]+)%\) sample=(\S+)", line)
            if match:
                k, n, count, ms, pct, tensor = match.groups()
                yield dict(**common, detail=True, category=tensor, k=k, n=n, calls=count, ms=ms, pct=pct)


def abi_results():
    for log in sorted((lab / "abi").glob("*-*-*.log")):
        origin, mesa, phase = log.stem.split("-")
        text = log.read_text()
        base = dict(origin=origin, mesa=mesa, phase=phase)
        if "Failed to parse Borealis binary tail" in text:
            yield dict(**base, result="compile failed", cached=0, submits=0)
            continue
        passes = [counters(x) for x in text.splitlines() if x.startswith("PASS push_bytes=")]
        hits = text.count("[cached]")
        if len(passes) != 3 or hits != (3 if phase == "read" else 0):
            raise ValueError(f"Incomplete cache or ABI validation in {log}")
        for metrics in passes:
            yield dict(**base, result="pass", cached=int(bool(hits)), **metrics)


def tests(src, label, checks, cycles, probes, orders, pairs, groups, bandwidth):
    meta = json.loads(src.read_text())
    base = str(src).removesuffix(".meta.json")
    log = Path(base + ".log").read_text()
    name = Path(base).name
    kind = "lifecycle" if "-lifecycle-" in name else name.split("-")[0]
    common = dict(label=label, mesa=driver(meta["driver"]), mode=meta["mode"],
                  build=meta["environment"]["AGB_BUILD_ID"][:12])
    model = name.split("-")[0] if kind == "lifecycle" else "-"
    trace = next((x for x in log.splitlines() if x.startswith("[agb]")), "")
    row = dict(**common, test=kind, model=model, **counters(trace))
    if kind == "bandwidth":
        with Path(base + ".csv").open() as file:
            records = list(csv.DictReader(file))
        bins = {(s["policy"], int(s["mib"])) for s in records}
        if (len(records) != 6 or bins != {(p, n) for p in ("pin", "stream") for n in (64, 256, 768)}
                or any(int(s["checksums"]) != 4096 * 30 or int(s["trials"]) != 25 or
                       abs((int(s["mib"]) << 20) / int(s["median_ns"]) - float(s["gb_s"])) > 0.001
                       for s in records)):
            raise ValueError(f"Incomplete bandwidth measurements {base}")
        bandwidth.extend(dict(**common, **record) for record in records)
    elif kind == "order":
        with Path(base + ".csv").open() as file:
            records = list(csv.DictReader(file))
        if (len(records) != 8 or any(int(r["stable_rows_changed"]) or int(r["wrong_sets"]) for r in records)):
            raise ValueError(f"Invalid top-k validation {base}")
        row.update(stable_rows=sum(int(r["rows"]) * int(r["reps"]) for r in records),
                   original_changed=sum(int(r["original_rows_changed"]) for r in records),
                   stable_changed=0, wrong_sets=0)
        orders.extend(dict(**common, **record) for record in records)
    elif kind == "probe":
        with Path(base + ".csv").open() as file:
            records = list(csv.DictReader(file))
        exact = [r for r in records if r["bits"] != "4" and float(r["max_abs"]) == 0]
        if len(exact) != 68 or len(records) != 104 or "SwiGLU differences vs ARM 0/262144" not in log:
            raise ValueError(f"Incomplete probe {base}")
        row.update(arm_exact=len(exact), swiglu_exact=262144, dense=len(records)-len(exact))
        paired = [counters(x) for x in log.splitlines() if x.startswith("PAIR m=")]
        if paired:
            if ([int(s["m"]) for s in paired] != [1, 2, 3, 4] or
                    any(int(s["outputs"]) != 8192 * int(s["m"]) or int(s["trials"]) != 24 for s in paired)):
                raise ValueError(f"Incomplete paired Q5_K probe {base}")
            row["paired_outputs"] = sum(int(s["outputs"]) * int(s["trials"]) for s in paired)
            pairs.extend(dict(**common, **s) for s in paired)
        grouped = [counters(x) for x in log.splitlines() if x.startswith("GROUP bits=")]
        if meta["environment"].get("GGML_AGX_GROUP_EXPERTS") == "1" and common["mesa"] == 27:
            shapes = [tuple(int(s[k]) for k in ("bits", "k", "n", "m", "chunks")) for s in grouped]
            if (shapes != [(5,2048,512,1057,2), (5,512,2048,529,2), (6,512,2048,1025,3)] or
                    any(int(s["outputs"]) != 8 * int(s["m"]) * int(s["n"]) or int(s["trials"]) != 3
                        for s in grouped) or int(row.get("grouped", 0)) < 21):
                raise ValueError(f"Incomplete grouped routing probe {base}")
            row["grouped_outputs"] = sum(int(s["outputs"]) * int(s["trials"]) for s in grouped)
            groups.extend(dict(**common, **s) for s in grouped)
        probes.extend(dict(**common, **record) for record in records)
    else:
        lines = Path(base + ".txt").read_text().splitlines()
        passed = next((counters(x) for x in lines if x.startswith("PASS ")), None)
        if not passed:
            raise ValueError(f"Failed {base}")
        row.update(passed)
        if kind == "lifecycle":
            if row.get("final_bytes") != "0":
                raise ValueError(f"Residual memory {base}")
            cycles.extend(dict(**common, model=model, **counters(x)) for x in lines if x.startswith("decode="))
    if meta["environment"].get("AGB_RUNTIME") and (not row.get("alloc") or row["alloc"] != row["free"]):
        raise ValueError(f"Check allocation accounting and --trace for {base}")
    checks.append(row)
    print(label, name, "pass")


def parity_metadata(label, record):
    folder = lab / "logs" / f"{label}-{record['case']}"
    meta = folder / (f"{record['model']}-compare-{record['mode']}"
                     f"-m{record['batch_m']}-n{record['n_tokens']}.meta.json")
    if meta.exists():
        info = json.loads(meta.read_text())
        extra = switches(info)
        extra.update(mesa=driver(info["driver"]),
                     build=info["environment"].get("AGB_BUILD_ID", "installed")[:12])
        path = meta.with_name(meta.name.removesuffix(".meta.json") + ".log")
        log = path.read_text(errors="replace") if path.exists() else None
        if log is not None:
            extra["prefill_match"] = "prefill argmax differs" not in log
            if "prefill_match" in record and record["prefill_match"] != extra["prefill_match"]:
                raise ValueError(f"Recorded first token disagrees with {path}")
            if record["exact"] and not extra["prefill_match"]:
                raise ValueError(f"Prefill changed before forced decoding at {path}")
        if info["environment"].get("AGB_TRACE") == "1" and log is not None:
            line = next((x for x in log.splitlines() if x.startswith("[agb]")), "")
            extra.update({"trace_" + name: count for name, count in counters(line).items()})
        return dict(label=label, **(extra | record))
    return dict(label=label, **record)


def repeated(src, label, repeats):
    rows = json.loads(src.read_text())
    if not isinstance(rows, list) or not rows or "digest" not in rows[0]:
        return
    for i, row in enumerate(rows, 1):
        timing = row["timing"]
        options = {key: value for key, value in row.items() if key not in ("timing", "fields", "digest")}
        repeats.append(dict(label=label, **options, run=i, pp=timing["prompt_n"], tg=timing["predicted_n"],
                            cached=timing.get("cache_n", 0), rate=round(timing["predicted_per_second"], 4),
                            output_sha256=row["digest"]))


def build_row(name):
    """Connect a measured build ID to its inference artifacts, excluding test-only changes."""
    if not name or name in (".", "..") or Path(name).name != name:
        raise ValueError("Expected a single build name.")
    root = lab if name == "default" else lab / "variants" / name
    info = json.loads((root / "bin/ready.json").read_text())
    cache = native_cache(root / "backend")
    if info.get("cache", cache) != cache:
        raise ValueError(f"Cached objects do not match build {name}")

    def digest(item):
        return hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()

    libraries = {}
    for lib in ("libggml-agx.so.1", "libagx_runtime.a", "libagx_policy.so"):
        actual = hashlib.sha256((root / "bin" / lib).read_bytes()).hexdigest()
        if actual != info["artifacts"][lib]:
            raise ValueError(f"Changed {lib} in build {name}")
        libraries[lib] = actual
    return dict(name=name, build=digest(info)[:12], ref=info["revision"],
                policy_inputs=digest(info["policy"]["inputs"]), runtime_inputs=digest(info["runtime"]["inputs"]),
                native_inputs=digest(info["native"]), native_cache=digest(cache), cache_in_manifest="cache" in info,
                verified=all(info[k]["verified"] and not info[k]["dev"] for k in ("policy", "runtime")),
                backend=libraries["libggml-agx.so.1"], policy=libraries["libagx_policy.so"],
                runtime=libraries["libagx_runtime.a"])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("labels", nargs="+")
    ap.add_argument("--out", type=Path, help="also write CSV evidence to this directory")
    ap.add_argument("--build", action="append", default=[], help="also identify this build (default or a variant name)")
    args = ap.parse_args()
    detail, summary, benches, parity = [], [], [], []
    checks, cycles, probes, edits, orders = [], [], [], [], []
    iteration, repeats, abi, pairs, waits, groups = [], [], [], [], [], []
    stages, turns, ops, bandwidth, copies, chunks, distribution, runtime_edits = [], [], [], [], [], [], [], []
    answers, growth, native, pending = [], [], [], []
    for label in args.labels:
        if not label or Path(label).name != label or label in (".", ".."):
            ap.error("expected local run labels")
        folder = lab / "logs" / label
        ref = lab / "logs" / f"{label}-parity.json"
        if label == "abi":
            abi.extend(abi_results())
        elif label == "iteration":
            for i, times in enumerate(json.loads((lab / "iteration.json").read_text()), 1):
                iteration.append(dict(edit=i, **times))
        elif ref.exists():
            for record in json.loads(ref.read_text()):
                parity.append(parity_metadata(label, record))
                print(label, record["case"], record["mode"], "max", record["max_diff"])
        if folder.exists():
            for src in sorted(folder.glob("*.json")):
                if src.name.endswith(".meta.json"):
                    if re.search(r"^(queue-|workspace-|probe-|order-|bandwidth-|\w+-lifecycle-)", src.name):
                        tests(src, label, checks, cycles, probes, orders, pairs, groups, bandwidth)
                    if "-dump-" in src.name:
                        stages.extend(profile(src, label))
                    continue
                if src.name == "edits.json":
                    record = json.loads(src.read_text())
                    copies.extend(dict(label=label, copy_ms=record["copy_ms"], bytes=record["bytes"], **row)
                                  for row in record["rows"])
                elif src.name == "runtime-edits.json":
                    runtime_edits.extend(dict(label=label, **row) for row in json.loads(src.read_text()))
                elif src.name.startswith("ops-"):
                    record = json.loads(src.read_text())
                    for name, counts in record["groups"].items():
                        ops.append(dict(label=label, mesa=record["mesa"], build=record["build"],
                                        tester=record["tester"], suite=record["suite"], op=name,
                                        hazard=record["flags"].get("GGML_AGX_HAZARD_CHECK", "0"),
                                        no_pin=record["flags"].get("AGB_NO_PIN", "0"),
                                        completed=record["completed"], passed=counts.get("pass", 0),
                                        failed=counts.get("fail", 0), skipped=counts.get("skip", 0)))
                elif src.name == "wait.json":
                    record = json.loads(src.read_text())
                    for row in record["rows"]:
                        waits.append(dict(label=label, mesa=record["mesa"], cap=record["cap"],
                                          build=record["build"][:12], backend=record["backend"][:12], **row))
                elif "-server-" in src.name:
                    server(src, label, detail, summary)
                elif "-bench-" in src.name:
                    bench(src, label, benches)
                elif src.name.endswith("-chunks.json"):
                    chunks.extend(dict(label=label, **row) for row in json.loads(src.read_text()))
                elif src.name == "distribution.json":
                    for row in json.loads(src.read_text()):
                        row.setdefault("fixed", str(int(row["stage"] == "matched" or row["mode"] in ("both", "runtime"))))
                        distribution.append(dict(label=label, **row))
                elif src.name.endswith(".native.json"):
                    native.append(dict(label=label, **json.loads(src.read_text())))
                elif src.name == "pending.json":
                    pending.extend(dict(label=label, **row) for row in json.loads(src.read_text()))
                elif src.name.endswith("-answers.json"):
                    for row in json.loads(src.read_text()):
                        row.setdefault("cap", row["budget"] + 64)
                        answers.append(dict(label=label, **row))
                elif src.name.endswith(".growth.json"):
                    log = src.with_name(src.name.removesuffix(".growth.json") + ".log").read_text()
                    if "prefill argmax differs" in log:
                        raise ValueError(f"First token changed in the workspace trace {src}")
                    growth.extend(dict(label=label, **(dict(prefill_match=True) | row))
                                  for row in json.loads(src.read_text()))
                elif src.name.endswith("-turns.json"):
                    turns.extend(dict(label=label, **row) for row in json.loads(src.read_text()))
                elif src.stem in ("control", "both", "installed", "runtime", "kernels", "draft", "stockwait"):
                    repeated(src, label, repeats)
        elif label not in ("abi", "iteration") and not ref.exists() and not any(
                (lab / "logs").glob(f"{label}-*-m*-*.json")):
            ap.error(f"Missing experiment {label}")
        for src in sorted((lab / "logs").glob(f"{label}-*-m*-*.json")):
            data = json.loads(src.read_text())
            if isinstance(data, dict) and "matrix" in data:
                edits.extend(dict(label=label, **{k: v for k, v in data.items() if k != "rows"}, **edit)
                             for edit in data["rows"])
    if args.out:
        args.out.mkdir(exist_ok=True, parents=True)
        if args.build:
            export(args.out / "builds.csv", [build_row(name) for name in dict.fromkeys(args.build)])
        for name, rows in (("requests", detail), ("server", summary), ("bench", benches), ("parity", parity), ("chunks", chunks),
                           ("checks", checks), ("lifecycle", cycles), ("probe", probes), ("live", edits),
                           ("distribution", distribution), ("runtime_edits", runtime_edits), ("answers", answers),
                           ("growth", growth), ("native", native), ("pending", pending),
                           ("wait", waits), ("pair_probe", pairs), ("group_probe", groups), ("order", orders),
                           ("iteration", iteration), ("copies", copies), ("repeat", repeats), ("abi", abi),
                           ("stages", stages), ("turns", turns), ("ops", ops), ("bandwidth", bandwidth)):
            export(args.out / f"{name}.csv", rows)


if __name__ == "__main__":
    main()
