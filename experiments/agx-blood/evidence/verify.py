#!/usr/bin/env python3
"""Recompute the published counts and rates locally. No models or GPU needed."""
import collections
import csv
import math
from pathlib import Path
import statistics


def rows(name):
    with Path(__file__).with_name(name + ".csv").open(newline="") as stream:
        yield from csv.DictReader(stream)


def check(valid, message):
    if not valid:
        raise ValueError(message)


def weights():
    payload = collections.defaultdict(dict)
    experts = collections.Counter()
    for r in rows("payload"):
        amount = int(r["bytes"])
        check(abs(amount / 2**30 - float(r["gib"])) <= .000051, f"Size of {r['group']}")
        check(r["group"] not in payload[r["model"]], f"Duplicate payload group {r['group']}")
        payload[r["model"]][r["group"]] = amount
    for r in rows("shapes"):
        experts[r["model"]] += int(r["bytes_each"]) * int(r["tensors"])
    for model in ("qwen", "q8", "q4"):
        check(experts[model] == payload[model]["routed experts"], f"Expert sizes for {model}")
        check(payload[model]["per_layer_token_embd.weight"] == 11520258048, f"Embedding size for {model}")
    check(experts["muse"] == 14911064064, "Muse matrix payload")
    other = sum(v for k, v in payload["qwen"].items() if k != "per_layer_token_embd.weight")
    print(f"Qwen UD has {other / 2**30:.2f} GiB of tensor data outside the per-layer embedding.")


def rates():
    # The columns up to "suite" describe the complete server configuration.
    summary = list(rows("server"))
    fields = list(summary[0])
    common = fields[:fields.index("suite")]
    def key(row):
        return tuple(row[name] for name in common)

    detail = collections.defaultdict(list)
    for r in rows("requests"):
        detail[key(r)].append(r)
    check(set(detail) == set(map(key, summary)), "Unpaired request or summary")
    print(f"{'Experiment':<16} {'Model':<6} {'Draft':<8} {'N':>2} {'Tokens':>8} "
          f"{'Mean':>8} {'Pooled':>8} {'With prompt':>12}")
    for run in summary:
        label, suite = run["label"], run["suite"]
        sample = [r for r in detail[key(run)] if suite == "all" or r["suite"] == suite]
        check(len(sample) == int(run["cases"]), f"Request count for {label} {suite}")
        def total(field):
            return sum(float(r[field]) for r in sample)
        check(len({(r["suite"], r["sample"]) for r in sample}) == len(sample), f"Duplicate sample in {label}")
        generated = total("tg")
        for name, value in (("generated", generated), ("prompt_tokens", total("pp")),
                            ("accepted", total("accepted")), ("drafted", total("draft_n")),
                            ("mean_ts", total("rate") / len(sample)),
                            ("median_ts", statistics.median(float(r["rate"]) for r in sample)),
                            ("prompt_s", total("pp_ms") / 1000), ("generation_s", total("tg_ms") / 1000),
                            ("elapsed_s", total("elapsed_s")),
                            ("pooled_ts", generated * 1000 / total("tg_ms")),
                            ("request_ts", generated / total("elapsed_s"))):
            # Individual rates and wall times have been rounded in the CSV.
            check(math.isclose(float(run[name]), value, abs_tol=.003), f"{label} {suite} {name}")
        if run.get("with_text"):
            with_text = sum(int(r["answer_chars"]) > 0 for r in sample)
            finished = sum(int(r["answer_chars"]) > 0 and r["end"] == "stop" for r in sample)
            check(int(run["with_text"]) == with_text and int(run["finished_text"]) == finished,
                  f"Returned text counts for {label} {suite}")
            check(total("answer_chars") == int(run["answer_chars"]), f"Answer character count for {label} {suite}")
            visible = []
            for r in sample:
                expected = r["stream"] == "True" and int(r["answer_chars"]) > 0
                check(expected == bool(r["first_answer_s"]), f"Missing or unexpected latency for {label}")
                if expected:
                    latency = float(r["first_answer_s"])
                    check(0 <= latency <= float(r["elapsed_s"]) + .0001, f"Invalid answer latency in {label}")
                    visible.append(latency)
            if visible:
                check(math.isclose(statistics.median(visible), float(run["median_first_answer_s"]), abs_tol=.0001),
                      f"Median latency for {label} {suite}")
        if run["drafted"] != "0":
            check(math.isclose(float(run["acceptance"]), total("accepted") / total("draft_n"), abs_tol=1e-5),
                  f"Draft acceptance for {label} {suite}")
        if run.get("server_cpu_s"):
            dt = total("interval_s")
            check(math.isclose(float(run["server_cpu_s"]), total("server_cpu_s"), abs_tol=.006),
                  f"CPU time for {label} {suite}")
            check(math.isclose(float(run["server_cpu_cores"]), total("server_cpu_s") / dt, abs_tol=.001),
                  f"Mean CPU cores for {label} {suite}")
            if run.get("client_compute_s"):
                check(math.isclose(float(run["client_fraction"]), total("client_compute_s") / dt, abs_tol=.0001),
                      f"DRM compute time for {label} {suite}")
            if run.get("client_resident_mib"):
                mb = statistics.median(float(r["client_resident_mib"]) for r in sample)
                check(math.isclose(float(run["client_resident_mib"]), mb, abs_tol=.011),
                      f"Client residency for {label} {suite}")
        if suite == "all" and len(sample) == 30:
            print(f"{label:<16} {run['model']:<6} {run['draft']:<8} {run['depth']:>2} {generated:8.0f} "
                  f"{total('rate')/len(sample):8.2f} {generated*1000/total('tg_ms'):8.2f} "
                  f"{generated/total('elapsed_s'):12.2f}")
    for r in rows("bench"):
        samples = list(map(float, r["samples"].split()))
        check(statistics.median(samples) == float(r["median_ts"]), f"Bench median for {r['label']}")


def consistency():
    # All of these runs hold the graph policy constant. Permit a missing
    # historical input digest only when sample, suite and prompt length match.
    groups = (["ud-fast", "ud-warm", "ud-peak", "ud-final", "ud-speed", "ud-event", "ud-tuned", "ud-balanced"],
              ["ud-tuned4", "ud-light4", "joint-chat"], ["stream-chat", "stream-peak", "joint-stream"],
              ["sumgate-a1", "sumgate-b1", "sumgate-b2", "sumgate-a2"])
    signatures = {}
    inputs = {}
    for r in rows("requests"):
        if not any(r["label"] in group for group in groups):
            continue
        ident = r["suite"], r["sample"]
        signature = tuple(r[k] for k in ("pp", "tg", "end", "draft_n", "accepted", "output_sha256"))
        items = signatures.setdefault(r["label"], {})
        check(ident not in items and signature[-1], f"Missing or duplicate sample {ident}")
        items[ident] = signature
        digest = r["input_sha256"]
        if digest:
            check(inputs.setdefault(ident, digest) == digest, f"Input mismatch for {ident}")
    for labels in groups:
        count = {"stream-chat": 9, "sumgate-a1": 6}.get(labels[0], 30)
        for label in labels:
            check(len(signatures[label]) == count and signatures[label] == signatures[labels[0]],
                  f"Output, length, stop reason or draft mismatch for {label}")
        print(f"Matched {count} response digests, lengths, stops and draft counts across {len(labels)} runs from {labels[0]}.")

    # Diagnostic failures are part of the result. Check their exact location
    # so that a new failure cannot hide behind an exempt experiment label.
    differences = {
        ("actual26", "installed"): "deep",
        ("actual26", "both"): "deep",
        ("dense26", "both"): "deep",
        ("opt58ref", "both"): "deep",
        ("check58", "both"): "deep",
        ("fold26", "both"): "verify batch coding2 short decode long coding",
        ("fold27", "both"): "verify batch coding2 short decode long coding",
        ("edge-recheck", "control"): "edge4",
        ("system-exact", "system"): "edge4 long deep",
        ("system-exact", "both"): "long",
        ("system-default-scores", "system"): "long deep",
        ("system-default-scores", "both"): "verify decode batch coding2 long deep",
    }
    expected = {(label, mode, case) for (label, mode), cases in differences.items() for case in cases.split()}
    seen, different = set(), set()
    counts = collections.Counter()
    for r in rows("parity"):
        key = r["label"], r["mode"], r["case"]
        check(key not in seen, f"Repeated comparison {key}")
        seen.add(key)
        if r["exact"] != "True":
            check(r["exact"] == "False", f"Missing verdict {key}")
            different.add(key)
        else:
            check(r["prefill_match"] == "True" and r["verdict"] == "PASS" and r["mismatches"] == "0" and
                  all(float(r[k]) == 0 for k in ("max_diff", "mean_diff", "p99_diff")),
                  f"Contradiction in exact scores {key}")
        if r["mode"] == "both":
            counts[r["label"]] += int(r["n_tokens"]) * int(r["n_vocab"])
    check(different == expected, f"Changed diagnostic results {different ^ expected}")
    for mode in ("system", "both"):
        for case in ("verify", "batch", "coding2", "short", "edge4", "long", "deep"):
            check(("system-exact", mode, case) in seen, f"Missing installed reference {mode} {case}")
        for case in ("verify", "decode", "batch", "coding2", "long", "deep"):
            check(("system-default-scores", mode, case) in seen, f"Missing default-mask run {mode} {case}")
    print(f"Verified {len(seen)-len(different)} exact replays and {len(different)} recorded differences.")
    check(counts["compact27"] == 234414080, "Incomplete Qwen reference")
    check(counts["final27q"] == 234414080, "Incomplete final Qwen comparison")
    check(counts["joint-exact"] == counts["final27q"], "Incomplete combined Q5 comparison")
    check(counts["final26q"] == 206602240, "Incomplete Mesa 26 Qwen comparison")
    check(counts["fixed-more"] == 15892480, "Incomplete long-prompt comparison")
    check(counts["sumexact"] == 59596800 and counts["minexact"] == 39731200,
          "Incomplete individual Q5 trials")
    check(counts["release27m"] == 38793216, "Incomplete Muse reference")
    check(counts["final26m"] == counts["final27m"] == 38793216, "Incomplete final Muse comparison")
    check(counts["final-widths"] == 29094912, "Incomplete Muse verification widths")
    for label, reference in (("final26m", "installed"), ("final27m", "control")):
        for mode in ("runtime", "both"):
            replays = [r for r in rows("parity") if (r["label"], r["mode"]) == (label, mode)]
            check({r["case"] for r in replays} == {"short", "verify", "decode", "long"} and
                  all(r["baseline"] == reference for r in replays) and
                  sum(int(r["n_tokens"]) * int(r["n_vocab"]) for r in replays) == counts[label],
                  f"Missing Muse replay or wrong reference for {label} {mode}")
    check({int(r["batch_m"]) for r in rows("parity") if r["label"] == "final-widths"} == {3, 4, 5},
          "Missing Muse score replay width")
    for r in rows("order"):
        check(r["stable_rows_changed"] == r["wrong_sets"] == "0", f"Top-k order or membership in {r['label']}")
    for r in rows("probe"):
        if r["bits"] in ("5", "6"):
            check(float(r["max_abs"]) == 0, f"ARM mismatch in {r['label']}")
    fault_counts = collections.Counter()
    for r in rows("live"):
        exact = r["differences"] == "0" and float(r["rel_l2"]) < 0.005
        check(exact == (r["exact"] == "True"), f"Live kernel verdict for {r['label']}")
        if r["label"] == "pack-check":
            matrix, edit = r["matrix"], r["candidate"]
            elements = {"gate5": 8192, "down6": 8388608}[matrix]
            check(r["with_pack"] == "True" and edit in ("policy", "zero-pack"), "Incomplete producer check")
            check(int(r["differences"]) == (0 if edit == "policy" else elements),
                  f"Unexpected producer error count {matrix}")
            fault_counts[matrix, edit] += 1
        if r.get("policy_sha256"):
            check(exact and len(r["policy_sha256"]) == 64, f"Invalid saved source for {r['label']}")
    check(len(fault_counts) == 4 and set(fault_counts.values()) == {3}, "Incomplete packer checks")
    grouped = collections.Counter()
    for r in rows("group_probe"):
        check(int(r["outputs"]) == int(r["m"]) * 8 * int(r["n"]), f"Grouped output count for {r['label']}")
        grouped[r["build"], r["label"]] += int(r["outputs"]) * int(r["trials"])
    for r in rows("checks"):
        check(r["alloc"] == r["free"], f"Unbalanced allocation counters in {r['label']}")
        if r["test"] == "lifecycle":
            check(r["final_bytes"] == "0", f"Retained bytes in {r['label']}")
        if r["test"] == "probe" and r.get("grouped_outputs"):
            check(grouped[r["build"], r["label"]] == int(r["grouped_outputs"]),
                  f"Grouped stress test coverage for {r['label']}")
    tests = collections.Counter()
    for r in rows("ops"):
        check(r["completed"] == "True" and r["failed"] == "0", f"Backend op failure in {r['label']}")
        if r["suite"] == "target":
            tests[r["label"]] += int(r["passed"])
    check(len(tests) >= 2 and set(tests.values()) == {41}, "Incomplete CPU comparisons")
    print("Checked benchmark medians, parity records, allocation balances and CPU comparison counts.")


def workspace_growth():
    capacities = {}
    pending = {}
    for r in rows("growth"):
        key = r["label"], r["case"], r["mode"], r["family"]
        previous, capacity, required = [int(r[k]) for k in ("previous", "capacity", "required")]
        check(previous == capacities.get(key, 0) and required > previous, f"Growth sequence {key}")
        check(capacity == ((max(262144, required) + 16383) // 16384) * 16384, f"Page allocation {key}")
        check(r["prefill_match"] == "True" and r["verdict"] == "PASS" and float(r["max_diff"]) == 0 and int(r["mismatches"]) == 0,
              f"Unexpected fixed-workspace scores {key}")
        capacities[key] = capacity
        if int(r["pending"]):
            check(previous > 0, f"No earlier workspace at {key}")
            pending.setdefault(key, []).append((previous, capacity))
    check(len(capacities) >= 2 and pending, "Missing growth trace")
    for label, case, mode, sizes in (
        ("growth27", "edge4", "control", [(1048576, 8388608), (8388608, 16777216)]),
        ("growth-long", "long", "both", [(671744, 5259264), (5259264, 10502144)]),
    ):
        check(pending[label, case, mode, "f16"] == sizes, f"Conversion growth changed {label}")
    check(pending["growth26", "deep", "both", "split"] == [(2129920, 3162112)], "Split-K growth changed")
    print("Checked workspace capacity changes and fixed-address scores.")


def turns():
    setup = {("qwen", "q8"), ("qwen", "q4"), ("muse", "off"), ("muse", "ngram")}
    found = collections.defaultdict(dict)
    replies = {}
    for row in rows("turns"):
        if row["label"] not in ("final-turns", "final-turns-q4", "final-turns-off"):
            continue
        key = row["model"], row["draft"]
        turn, reuse = int(row["turn"]), row["reuse"] == "True"
        cache, new = int(row["cached"]), int(row["processed"])
        check((turn, reuse) not in found[key], f"Duplicate turn {key} {turn}")
        check(reuse == (cache > 0) and new > 0 and row["correct"] == "True", f"Turn check {key} {turn}")
        digest = row["output_sha256"]
        check(len(digest) == 64 and replies.setdefault(turn, digest) == digest, f"Reply changed {key} {turn}")
        found[key][turn, reuse] = cache + new
    check(set(found) == setup, "Missing chat setup")
    for key, items in found.items():
        check(len(items) == 5 and (1, False) in items, f"Missing initial prompt {key}")
        for turn in (2, 3):
            check(items[turn, True] == items[turn, False], f"Prompt lengths differ {key} {turn}")
    print("Matched 20 chat replies and checked all eight reused prefixes.")


def captured_inputs():
    seen = collections.defaultdict(list)
    edits = collections.defaultdict(list)
    for row in rows("live"):
        shape = (row["matrix"], int(row["tokens"]))
        if row["label"] == "inputs":
            seen[shape].append(row)
        if row["label"] == "final-edits":
            edits[shape].append(row)
    check(len(seen) == 14, "Missing layer captures")
    accepted = {"muse-pack": 1, "muse-output": 1, "muse-query": 4, "muse-down": 4}
    for (name, tokens), trials in seen.items():
        check(collections.Counter(int(r["groups"]) for r in trials) == {1: 3, 2: 3, 4: 3},
              f"Missing captured trials at {name} M={tokens}")
        digests = {r["inputs_sha256"] for r in trials}
        check(len(digests) == 1 and len(digests.pop()) == 64, f"Inputs changed at {name} M={tokens}")
        for r in trials:
            if name not in accepted:
                check(r["id_stride"] == "256" and 0 < int(r["distinct_experts"]) <= min(256, tokens * 8),
                      f"Invalid routes for {name}")
            exact = name not in accepted or int(r["groups"]) == accepted[name]
            check(exact == (r["exact"] == "True"), f"Unexpected replay result at {name} M={tokens}")
    trials = []
    for key in (("gate4", 2), ("gate5", 2), ("down5", 1), ("down6", 2)):
        block = edits[key]
        check(len(block) == 8 and all(r["dev"] == r["exact"] == "True" for r in block), f"Edit sequence {key}")
        trials.extend(block[1:])
    build, total = [statistics.median(float(t[k]) for t in trials) for k in ("blood_ms", "total_ms")]
    print(f"Checked 126 captured trials and 28 warm edits. Median compile {build:.2f} ms, total {total:.2f} ms.")


def scored():
    tasks = {}
    comparisons = collections.defaultdict(set)
    pairs = collections.defaultdict(dict)
    counts = collections.Counter()
    for r in rows("answers"):
        fast = r["label"] == "answer-fast"
        mode = "qwen-fast" if fast else r["mode"]
        setup = (r["model"], mode, r["draft"], r["effort"], r["budget"], r["cap"])
        item = (r["task"], int(r["number"]))
        if fast:
            check(r["mode"] == "both" and r["event_us"] == "30000" and r["pre_sums"] == "3" and
                  float(r["warm_s"]) > 0, f"Fast launch settings {item}")
        if r["mode"] == "both" and r["label"] in ("answer-fast", "answer-reason"):
            pairs[r["label"]][item] = tuple(r[k] for k in ("answer_sha256", "finish", "prompt",
                                                            "generated", "drafted", "accepted"))
        check(item not in comparisons[setup], f"Repeated scored item {item} in {setup}")
        comparisons[setup].add(item)
        pair = r["prompt_sha256"], r["expected_sha256"]
        check(tasks.setdefault(item, pair) == pair, f"Scored input or answer changed in {item}")
        check(len(r["answer_sha256"]) == 64 and all(len(col) == 64 for col in pair), f"Missing digest {item}")
        correct = r["answer_sha256"] == pair[1] and r["finish"] == "stop"
        check(correct == (r["correct"] == "True"), f"Incorrect grading {item}")
        check(0 <= int(r["accepted"]) <= int(r["drafted"]), f"Draft counts {item}")
        check(bool(r["first_answer_s"]) == (int(r["answer_chars"]) > 0), f"Answer time {item}")
        if r["first_answer_s"]:
            check(0 <= float(r["first_answer_s"]) <= float(r["elapsed_s"]) + .000001,
                  f"Answer time out of range {item}")
        check(0 < int(r["generated"]) <= int(r["cap"]) and int(r["prompt"]) + int(r["cap"]) <= 8192,
              f"Invalid length for {item}")
        counts[setup] += correct
    expected = {(key, i) for key in ("trace", "filter", "lookup") for i in range(8)}
    for setup, seen in sorted(comparisons.items()):
        check(seen == expected, f"Incomplete scored questions {setup}")
        print(" ".join(setup), counts[setup], "of", len(seen), "exact answers")
    check(len(comparisons) == 11, "Incomplete scoring runs")
    check(len(pairs["answer-reason"]) == 24 and pairs["answer-fast"] == pairs["answer-reason"],
          "Fast launcher answers or draft counts changed")
    for effort, budget, score in (("low", "256", 23), ("off", "0", 11)):
        check(counts["qwen", "both", "q4", effort, budget, "320"] == score, f"Qwen 320-token result {effort}")
    check(counts["muse", "both", "off", "low", "128", "192"] == 24, "Muse exact answers")


def standalone():
    import hashlib
    patch = Path(__file__).resolve().parents[1] / "trials/stock-workspaces.patch"
    fingerprint = hashlib.sha256(patch.read_bytes()).hexdigest()
    references = {(r["case"], r["mesa"], r["ubatch"]): (r["reference_sha256"], r["batch_m"])
                  for r in rows("growth")}
    cases = set()
    for r in rows("native"):
        key = r["case"], r["mesa"], r["ubatch"]
        check(key not in cases and r["mode"] == "native" and r["patch"] == fingerprint,
              f"Standalone patch mismatch {key}")
        cases.add(key)
        check((r["reference_sha256"], r["batch_m"]) == references[key],
              f"Standalone replay reference {key}")
        check(r["prefill_match"] == "True" and r["verdict"] == "PASS" and
              r["mismatches"] == "0" and float(r["max_diff"]) == 0 and
              int(r["n_tokens"]) * int(r["n_vocab"]) == 7946240, f"Standalone replay mismatch {key}")
        check(r["outputs"] == "7676928" and r["scratch_bytes"] == "41943040",
              f"Standalone regression test {key}")
    check(cases == {("deep", "26", "512"), ("edge4", "27", "2048")}, "Incomplete native patch checks")
    print("Checked the standalone GEMM patch and both native replays.")


def replay_widths():
    seen = {}
    for r in rows("chunks"):
        model, mode, width = r["model"], r["mode"], int(r["batch_m"])
        key = model, mode, width
        check(key not in seen and int(r["n_tokens"]) == 64, f"Duplicate or short replay {key}")
        scores = tuple(float(r[k]) for k in ("max_diff", "mean_diff", "p99_diff"))
        check(all(math.isfinite(x) and x >= 0 for x in scores), f"Invalid scores {key}")
        if width == 1:
            check(not any(scores) and r["verdict"] == "PASS" and r["mismatches"] == "0",
                  f"Nonzero width-one error {key}")
        seen[key] = (r["reference_sha256"], r["n_vocab"], scores, r["mismatches"], r["verdict"])
    for model, mode, count in (("qwen", "control", 4), ("muse", "installed", 5)):
        baseline = seen[model, mode, 1][0]
        for width in range(1, count + 1):
            record = seen[model, mode, width]
            check(baseline == record[0] and record == seen[model, "both", width],
                  f"Cross-width summary changed at {model} M={width}")
    print("Checked 18 replays and their width-one controls.")


def timing():
    measured = list(rows("iteration"))
    check({int(r["edit"]) for r in measured} == set(range(1, 10)) and len(measured) == 9,
          "Expected nine warm edits")
    for r in measured:
        for field in ("release_lock", "dev_lock", "blood_check", "blood_test", "cpp_cdm_relinked",
                      "cpp_isolated_relinked", "blood_policy_so"):
            check(math.isfinite(float(r[field])) and float(r[field]) > 0, f"Invalid {field}")
        for prefix in ("blood", "blood_dev"):
            earlier = float(r["blood_archive"]) if prefix == "blood" else 0
            for suffix in ("_relinked", "_relinked_tested", "_relinked_tested_gpu"):
                later = float(r[prefix + suffix])
                check(earlier < later and math.isfinite(later), f"Unexpected timing order at edit {r['edit']}")
                earlier = later
    print("Checked all nine compile, relink, host and device timing sequences.")


def answer_limits():
    def samples(label):
        return {(r["suite"], r["sample"]): r for r in rows("requests") if r["label"] == label}

    short, full, long = map(samples, ("joint-stream", "joint-chat", "joint-long"))
    check(len(short) == 9 and len(long) == 30 and short.keys() <= long.keys() == full.keys(),
          "Incomplete set of Qwen answer tests")
    for key, row in long.items():
        check(row["cap"] == "4096" and row["reasoning_budget"] == "256" and row["effort"] == "low"
              and row["stream"] == "True" and int(row["pp"]) + int(row["tg"]) <= int(row["context"])
              and row["input_sha256"] and row["input_sha256"] == full[key]["input_sha256"],
              f"Wrong long request or missing prompt {key}")
        check(row["end"] in ("length", "stop") and (row["end"] != "length" or row["tg"] == "4096"),
              f"Unexpected stop at {key}")
    for key, row in short.items():
        same = ("build", "wait", "context", "kv", "ubatch", "effort", "sampling", "reasoning_budget",
                "stream", "draft", "pre_sums", "depth", "pp", "input_sha256")
        check(row["cap"] == "2048" and all(row[k] == long[key][k] for k in same),
              f"Request changed in output limit comparison {key}")
        if row["end"] == "stop":
            check(all(row[k] == long[key][k] for k in ("end", "tg", "draft_n", "accepted", "output_sha256")),
                  f"Changed answer within shorter limit {key}")
    finished = [sum(variant[k]["end"] == "stop" and int(variant[k]["answer_chars"]) > 0 for k in short)
                for variant in (short, long)]
    check(finished == [3, 6], "Unexpected matched answer counts")
    print("Checked the same 30 source messages and nine matched output limits.")


def pending_addresses():
    checks = {}
    for r in rows("pending"):
        mesa, case = r["mesa"], r["case"]
        key = mesa, case
        check(key not in checks and int(r["launches"]) > 0, f"Invalid recording {key}")
        checks[key] = r
        if case in ("growing", "split"):
            expected = "gemm-x-f16-slc" if case == "growing" else "gemm-splitk-slc"
            growth = int(r["bytes"]), int(r["offset"]), int(r["launches"])
            check(growth == ((262144, 8, 4) if case == "growing" else (2129920, 16, 8)),
                  f"Unexpected pending address or recording length {key}")
            check(r["result"] == "blocked" and r["recordings"] == "0" and r["buffer"] == expected
                  and r["field"] == "push" and 0 <= int(r["interior"]) < int(r["bytes"]),
                  f"Expected a pending address in the old allocation path {key}")
        else:
            check(r["result"] == "pass" and int(r["recordings"]) > 0 and int(r["words"]) > 0,
                  f"Missing recorded push data {key}")
            if case in ("fixed", "blood"):
                check(r["outputs"] == "7676928" and r["scratch_bytes"] == "41943040" and r["recordings"] == "3"
                      and r["launches"] == "30",
                      f"Fixed-workspace regression {key}")
            else:
                expected = ("hc27-deep", 5582, 3) if case == "qwen" else ("packed26-long", 3037, 2)
                check((r["reference"], int(r["launches"]), int(r["recordings"])) == expected,
                      f"Incorrect command recording for {key}")
                check(len(r["reference_sha256"]) == 64 and int(r["outputs"]) == (7946240 if case == "qwen" else 6465536),
                      f"Missing model replay {key}")
    expected = {(mesa, case) for mesa in ("26", "27") for case in ("growing", "split", "fixed", "blood")}
    check(set(checks) == expected | {("26", "muse"), ("27", "qwen")}, "Missing pending-address tests")
    print("Checked two rejected growth paths and both fixed controls per driver, plus the model replays.")


def predictions():
    seen = {}
    inputs = set()
    for r in rows("distribution"):
        key = (r["label"], r["stage"])
        check(key not in seen, f"Duplicate distribution row {key}")
        seen[key] = tuple(float(r[k]) for k in ("base_ppl", "ppl", "mean_kld", "median_kld",
                                               "max_kld", "same_top_pct"))
        inputs.add((r["input_sha256"], r["tokens_sha256"]))
        check(int(r["positions"]) == int(r["chunks"]) * (int(r["context"]) // 2 - 1) == 4080,
              f"Unexpected token count {key}")
        ratio = float(r["ppl"]) / float(r["base_ppl"])
        check(all(math.isfinite(v) and v >= 0 for v in seen[key]) and ratio > 0,
              f"Invalid prediction statistics {key}")
        check(math.isclose(ratio, float(r["ratio"]), abs_tol=.000001), f"PPL ratio {key}")
        check(0 <= float(r["same_top_pct"]) <= 100 and math.isfinite(float(r["mean_kld"])),
              f"Invalid distribution score {key}")
        if r["stage"] == "repeat":
            check(float(r["same_top_pct"]) == 100, f"Unstable reference {key}")
    check(len(inputs) == 1 and ("qwen-distribution", "candidate") in seen, "Teacher-forced inputs differ")
    for label, stages in (
        ("qwen-diagnostic", ("native", "repeat")),
        ("qwen-diagnostic", ("ordered", "original", "unlimited")),
        ("qwen-diagnostic", ("guard", "matched", "candidate")),
        ("qwen-ownership", ("native", "fixed", "runtime", "repeat")),
        ("qwen-matched", ("candidate", "repeat")),
    ):
        check(len({seen[label, stage] for stage in stages}) == 1, f"Distribution summaries differ {label} {stages}")
    for stage in ("repeat", "candidate", "original"):
        check(seen["qwen-diagnostic", stage] == seen["qwen-ownership", stage],
              f"Placement diagnostic changed {stage}")
    for stage in ("repeat", "candidate"):
        check(seen["qwen-diagnostic", stage] == seen["qwen-distribution", stage],
              f"Repeated predictions changed {stage}")
    print("Checked fixed text, token inputs and matched predictions at 4,080 positions per run.")


def builds():
    variants = {r["name"]: r for r in rows("builds")}
    for name in ("release6be", "dual", "realids", "replay", "packs", "default"):
        check(variants[name]["verified"] == "True", f"Unverified release {name}")
        for k in ("ref", "policy_inputs", "runtime_inputs", "native_inputs", "native_cache", "policy", "runtime"):
            check(variants[name][k] and variants[name][k] == variants["release6be"][k],
                  f"Different {k} in {name}")
    check(variants["default"]["backend"] == variants["release6be"]["backend"],
          "Refreshing the test binaries also changed the release backend")
    rebuilt = [r for r in rows("checks") if r["label"] == "rebuilt-check"]
    check(len(rebuilt) == 1 and rebuilt[0]["build"] == variants["default"]["build"]
          and rebuilt[0]["test"] == "workspace" and rebuilt[0]["alloc"] == rebuilt[0]["free"] == "29",
          "Missing workspace check after refreshing the test binaries")
    for name in ("minbest", "sumport", "mixed-qa"):
        trial, base = variants[name], variants["release6be"]
        check(trial["verified"] == "True" and trial["ref"] == base["ref"], f"Unverified experiment {name}")
        check(trial["policy_inputs"] != base["policy_inputs"] and trial["runtime_inputs"] == base["runtime_inputs"],
              f"Unexpected Blood input changes {name}")
        check((trial["native_inputs"] == base["native_inputs"]) == (name == "minbest"),
              f"Unexpected native input changes {name}")
    check(variants["mixed-qa"]["native_inputs"] == variants["sumport"]["native_inputs"],
          "Combined build is missing the activation packing hooks")
    edits = list(rows("runtime_edits"))
    trials = [r for r in edits if r["label"] == "runtime-typing"]
    check(len(trials) == 11 and len({r["digest"] for r in trials}) == 11, "Missing runtime edits")
    for r in edits:
        expected = "build" if r["label"] == "runtime-typing" and r["trial"] == "6" else "pass"
        check(r["step"] == expected, f"Unexpected runtime result in {r['label']} {r['trial']}")
        if r["gpu"] == "True":
            check(r["queue_submit"] == "807" and r["queue_alloc"] == r["queue_free"], "Queue edit check")
            wait = float(r["queue_lock_ms"]) + float(r.get("workspace_lock_ms") or 0)
            check(wait >= 0 and float(r["active_ms"]) > 0 and math.isclose(
                float(r["active_ms"]) + wait, float(r["elapsed_ms"]), abs_tol=.002),
                "Queue timing includes another benchmark")
        if r["workspace"] == "True":
            check(r["workspace_submit"] == "3" and r["workspace_alloc"] == r["workspace_free"],
                  "Workspace edit check")
    print(f"Checked the release fingerprints and {len(edits)} isolated runtime trials.")


if __name__ == "__main__":
    weights()
    rates()
    consistency()
    workspace_growth()
    turns()
    captured_inputs()
    scored()
    standalone()
    replay_widths()
    timing()
    answer_limits()
    pending_addresses()
    predictions()
    builds()
