#!/usr/bin/env python3
"""Materialize SpecBench's public test inputs under build/. No model or result uploads."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path

from run import lab

spec = lab / "spec"
os.environ.update(HF_HOME=str(spec / "hf"), HF_HUB_DISABLE_TELEMETRY="1",
                  HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DISABLE_XET="1",
                  HF_DATASETS_DISABLE_PROGRESS_BARS="1", HF_HUB_DISABLE_PROGRESS_BARS="1",
                  MPLCONFIGDIR=str(spec / "mpl"), OPENBLAS_NUM_THREADS="1")


def main():
    from speculation_benchmark.suites.loaders import load_suite, SuiteSpec
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("suites", nargs="*", default=["coding", "knowledge_work", "multimodal"])
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()
    print("SpecBench", importlib.metadata.version("specbench-cli"))
    spec.mkdir(parents=True, exist_ok=True)
    for suite in args.suites:
        if suite not in ("coding", "multimodal", "knowledge_work"):
            ap.error(f"Unknown suite {suite}")
        dst = spec / (suite + ".json")
        samples = load_suite(SuiteSpec(capability=suite, source="preset:" + suite, limit=args.limit))
        if len(samples) != args.limit:
            raise ValueError(f"{suite} had {len(samples)} items")
        data = [{"id": x.sample_id, "dataset": x.source_dataset, "messages": x.messages} for x in samples]
        blob = json.dumps(data, ensure_ascii=False).encode()
        dst.write_bytes(blob)
        print(suite, len(samples), len(blob), hashlib.sha256(blob).hexdigest(), flush=True)


if __name__ == "__main__":
    main()
