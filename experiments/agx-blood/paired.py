#!/usr/bin/env python3
"""Compare two runs with the same sample IDs, reporting all pairs and identical responses."""
import argparse
import csv
from pathlib import Path
import statistics

from results import export


def data(rows, label, model, mode, depth, draft):
    out = {}
    for row in rows:
        if (row["label"], row["model"], row["mode"], row["depth"]) != (label, model, mode, depth):
            continue
        if depth != "0" and row["draft"] != draft:
            continue
        key = (row["suite"], row["sample"])
        if key in out:
            raise ValueError(f"Repeated ID {key} in {label}")
        out[key] = row
    if not out:
        raise ValueError(f"No matches for {label}, {model}, {mode}, depth {depth}, {draft}")
    return out


def pair(rows, model, left, right, draft="q8", require_identical=False, after_draft=None):
    after_draft = after_draft or draft
    a = data(rows, left[0], model, *left[1:], draft)
    b = data(rows, right[0], model, *right[1:], after_draft)
    heads = (draft if left[2] != "0" else "-", after_draft if right[2] != "0" else "-")
    name = heads[0] if heads[0] == heads[1] else " to ".join(heads)
    if a.keys() != b.keys():
        raise ValueError("Expected the same sample IDs")
    for key in a:
        if any(a[key][field] != b[key][field] for field in ("context", "kv", "ubatch", "cap", "pp")):
            raise ValueError(f"Mismatched settings or prompt length for {key}")
        if a[key].get("effort", "default") != b[key].get("effort", "default"):
            raise ValueError(f"Mismatched template effort for {key}")
        if (a[key].get("input_sha256") and b[key].get("input_sha256") and
                a[key]["input_sha256"] != b[key]["input_sha256"]):
            raise ValueError(f"Input content changed for {key}")
        if require_identical:
            if a[key].get("stream") != b[key].get("stream"):
                raise ValueError("Streaming hashes cover only final text")
            for field in ("output_sha256", "tg", "end", "accepted", "draft_n"):
                if a[key].get(field) in ("", None) or a[key][field] != b[key].get(field):
                    raise ValueError(f"Missing or different {field} for {key}")
    results = []
    for suite in [*dict.fromkeys(k[0] for k in a), "all"]:
        keys = [k for k in a if suite == "all" or k[0] == suite]
        for identical in [False, True]:
            selected = [k for k in keys if not identical or (a[k].get("output_sha256") and
                        a[k]["output_sha256"] == b[k].get("output_sha256"))]
            if not selected:
                continue
            base, trial = ([float(run[k]["rate"]) for k in selected] for run in (a, b))
            delta = [y-x for x, y in zip(base, trial)]
            times = {}
            for key, factor in (("pp_ms", .001), ("tg_ms", .001), ("elapsed_s", 1), ("server_cpu_s", 1)):
                if all(run[k].get(key) not in (None, "") for run in (a, b) for k in selected):
                    times[key.removesuffix("_ms").removesuffix("_s") + "_saved_s"] = round(
                        sum(float(a[k][key]) - float(b[k][key]) for k in selected) * factor, 4)
            results.append(dict(model=model, before="/".join(left), after="/".join(right), draft=name, suite=suite,
                                subset="identical" if identical else "all", cases=len(selected),
                                before_ts=round(statistics.mean(base), 3), after_ts=round(statistics.mean(trial), 3),
                                change_pct=round(100*(statistics.mean(trial)/statistics.mean(base)-1), 2),
                                median_delta=round(statistics.median(delta), 3), faster=sum(d>0 for d in delta),
                                **times))
    return results


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("src", type=Path, help="requests.csv from results.py")
    ap.add_argument("model")
    ap.add_argument("before", nargs=3, metavar=("LABEL", "MODE", "DEPTH"))
    ap.add_argument("after", nargs=3, metavar=("LABEL", "MODE", "DEPTH"))
    ap.add_argument("--draft", default="q8")
    ap.add_argument("--after-draft", help="select a different head for the second run")
    ap.add_argument("--require-identical", action="store_true",
                    help="fail on changes to response hashes, lengths, finish reasons or draft counts")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    with args.src.open() as stream:
        records = pair(list(csv.DictReader(stream)), args.model, args.before, args.after,
                       args.draft, args.require_identical, args.after_draft)
    for row in records:
        print(row["suite"], row["subset"], row["cases"], row["before_ts"], row["after_ts"],
              row["change_pct"], "%", row["faster"], "faster")
    if args.out:
        export(args.out, records)


if __name__ == "__main__":
    main()
