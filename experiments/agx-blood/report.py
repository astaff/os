#!/usr/bin/env python3
"""Build an offline comparison of matched local requests, using only requests.csv."""
import argparse
import csv
import json
from pathlib import Path
import statistics


comparisons = [
    ("Qwen UD · Backend", "system-chat", "ud-balanced",
     "Installed", "Blood backend", "Both runs use the Q8_0 draft. Placement, graph fusions, synchronization and compilation differ."),
    ("Qwen UD · Chat launchers", "stream-chat", "joint-stream",
     "Default wait", "qwen-fast", "Q4_0 draft, low effort and a 256-token reasoning budget. Both runs returned the same text. The fast launcher adds two Q5 changes, a pre-read and 30 ms events."),
    ("Qwen UD · Wait policy", "ud-balanced", "ud-tuned",
     "Default wait", "30 ms events", "Both use the Q8_0 draft. The event run also pre-read the embedding. Startup and that pre-read are excluded."),
    ("Qwen UD · Draft head", "ud-tuned", "ud-tuned4",
     "Q8_0 draft", "Q4_0 draft", "The UD target stays fixed. Changing proposals can change the token batches and rounding."),
    ("Qwen UD · Q4 wait", "ud-light4", "ud-tuned4",
     "Default wait", "30 ms events", "Both use the Q4_0 draft. Only the event run pre-read the token embedding."),
    ("Qwen UD · Q5 kernels", "ud-tuned4", "joint-chat",
     "Working build", "Both Q5 changes", "Both use the Q4_0 draft, 30 ms events and a pre-read. Only 11 requests returned visible answer text within the cap. This measures generation including reasoning."),
    ("Qwen UD · CPU trade-off", "ud-light4", "joint-chat",
     "Default wait", "Fast configuration", "Both use the Q4_0 draft. The fast configuration adds both Q5 changes, a 30 ms event wait and a pre-read. Startup and the pre-read are timed separately."),
    ("Qwen UD · Thinking", "ud-sampled", "ud-replies",
     "Thinking", "Thinking off", "The same source messages use different prompt templates and model sampling presets. Both use fixed one-token probabilistic Q4_0 drafting."),
    ("Qwen UD · First text", "stream-512", "stream-off",
     "512 thinking tokens", "Thinking off", "Time to first visible text includes prompt processing. The two modes also differ in chat template and sampling settings."),
    ("Qwen UD · Thinking budget", "stream-default", "stream-512",
     "Default thinking", "512 thinking tokens", "Five default requests returned no final answer text. First-text medians exclude requests without visible text. Compare the counts as well."),
    ("Qwen UD · Low effort", "stream-512", "stream-low",
     "512 thinking tokens", "Low effort, 256", "Both use model sampling, event waits and one fixed probabilistic Q4_0 proposal. The reasoning budget and template change together."),
    ("Qwen UD · Interactive use", "stream-low", "stream-chat",
     "Model sampling", "Greedy chat", "Both use low effort and a 256-token reasoning budget. Greedy chat also uses adaptive drafting, default waits and no explicit pre-read."),
    ("Qwen UD · Interactive wait", "stream-chat", "stream-peak",
     "Default wait", "30 ms events", "Same Q4_0 draft, low effort and 256-token reasoning budget. The event run also read the embedding before requests. That took 2.45 seconds separately."),
    ("Qwen Q8_0 · PR 3", "pr-full/installed/0/-", "pr-full/installed/1/q8",
     "No draft", "Q8_0 draft", "Local reproduction on Mesa 26 using the archived Q8_0 target on T7. CPU counters were unavailable for these runs."),
    ("Muse · Low effort", "muse-long-low/both/0/-", "muse-long-low/both/7/ngram",
     "No draft", "Lookup 7", "These six prompts use low reasoning effort. Lookup proposes up to seven tokens from repeated text."),
    ("Muse · Default effort", "muse-long-default/both/0/-", "muse-long-default/both/7/ngram",
     "No draft", "Lookup 7", "The default template often repeats earlier text. This sample favors lookup and several answers reached the cap."),
    ("Muse · Model sampling", "muse-model/both/0/-", "muse-model/both/7/ngram",
     "No draft", "Lookup 7", "Both runs use low effort and model sampling. One response stopped earlier with lookup, changing the number of tokens generated."),
]


def choose(rows, selector):
    chosen = {}
    configurations = set()
    parts = selector.split("/")
    if len(parts) not in (1, 4):
        raise ValueError("Use a label or label/mode/depth/draft")
    for r in rows:
        if [r[k] for k in ("label", "mode", "depth", "draft")][:len(parts)] != parts:
            continue
        identity = (r["suite"], r["sample"])
        if identity in chosen:
            raise ValueError(f"Multiple runs match {selector}. Specify mode, depth and draft.")
        configurations.add(tuple(r[k] for k in list(r)[:list(r).index("request")]))
        chosen[identity] = r
    if len(configurations) != 1:
        raise ValueError(f"Expected one configuration for {selector}")
    return chosen


def aggregate(sample):
    def total(key):
        return sum(float(r[key]) for r in sample)

    def recorded(key):
        return all(r.get(key) not in (None, "") for r in sample)

    visible = [float(r["first_answer_s"]) for r in sample if r.get("first_answer_s")]
    return dict(count=len(sample), mean=total("rate") / len(sample), pooled=total("tg") * 1000 / total("tg_ms"),
                overall=total("tg") / total("elapsed_s"), seconds=total("elapsed_s"), tokens=total("tg"),
                prompt=total("pp_ms") / 1000, decode=total("tg_ms") / 1000,
                cores=total("server_cpu_s") / total("interval_s") if recorded("server_cpu_s") else None,
                compute=100 * total("client_compute_s") / total("interval_s") if recorded("client_compute_s") else None,
                resident=(statistics.median(float(r["client_resident_mib"]) for r in sample) / 1024
                          if recorded("client_resident_mib") else None),
                accept=100 * total("accepted") / total("draft_n") if total("draft_n") else None,
                withText=sum(int(r["answer_chars"]) > 0 for r in sample) if recorded("answer_chars") else None,
                first=statistics.median(visible) if visible else None,
                stops=sum(r["end"] == "stop" for r in sample))


def comparison(rows, title, left, right, before, after, note):
    a, b = choose(rows, left), choose(rows, right)
    if a.keys() != b.keys():
        raise ValueError(f"Different inputs for {title}")
    for k in a:
        if any(a[k][col] != b[k][col] for col in ("model", "context", "kv", "ubatch", "cap", "stream")):
            raise ValueError(f"Different model, cache, batch, stream or output cap for {title}")
        if a[k].get("input_sha256") and b[k].get("input_sha256") and a[k]["input_sha256"] != b[k]["input_sha256"]:
            raise ValueError(f"Different prompt content for {title}")
    suites = {}
    for suite in ["all", *dict.fromkeys(k[0] for k in a)]:
        keys = [k for k in a if suite == "all" or k[0] == suite]
        runs = [aggregate([data[k] for k in keys]) for data in (a, b)]
        matches = sum(bool(a[k]["output_sha256"]) and a[k]["output_sha256"] == b[k]["output_sha256"] for k in keys)
        suites[suite] = dict(runs=runs, matches=matches)
    first = next(iter(a.values()))
    return dict(title=title, names=[before, after], labels=[left, right], note=note, suites=suites,
                cap=int(first["cap"]), stream=first["stream"] == "True")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("folder", nargs="?", type=Path, default=Path(__file__).parent / "evidence")
    ap.add_argument("--pair", nargs=2, action="append", metavar=("BEFORE", "AFTER"),
                    help="one label or label/mode/depth/draft per side. May be repeated.")
    ap.add_argument("--out", type=Path, help="defaults to compare.html next to requests.csv")
    ap.add_argument("--check", action="store_true", help="compare the report with the current measurements")
    args = ap.parse_args()
    with (args.folder / "requests.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    tests = comparisons if not args.pair else [
        (f"{a} to {b}", a, b, a, b, "Matched local sample IDs. Review the run settings in requests.csv.") for a, b in args.pair]
    try:
        records = [comparison(rows, *test) for test in tests]
    except ValueError as exc:
        ap.error(str(exc))
    data = json.dumps(records, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    path = args.out or args.folder / "compare.html"
    if path.suffix != ".html":
        ap.error("Output needs an .html extension")
    source = Path(__file__).with_name("compare.html.in").read_text()
    rendered = source.replace("AGX_COMPARISONS", data)
    if args.check:
        if not path.is_file() or path.read_text() != rendered:
            ap.error("Missing or stale report. Run again without --check.")
    else:
        path.write_text(rendered)
    print(f"{len(records)} comparisons in {path}")


if __name__ == "__main__":
    main()
