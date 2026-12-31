#!/usr/bin/env python3
"""Recreate the measured tables in temporary storage and compare with this snapshot."""
import argparse
import csv
from pathlib import Path
import subprocess
import sys
import tempfile


here = Path(__file__).resolve().parent
project = here.parent


def run(script, *args, stdout=subprocess.DEVNULL):
    subprocess.run([sys.executable, "-B", script, *args], cwd=project, check=True, stdout=stdout)


def pairs(folder):
    # Reuse the public analysis functions. No models are loaded.
    sys.path.insert(0, str(project))
    from paired import pair
    from results import export

    with (folder / "requests.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    with (here / "comparisons.csv").open(newline="") as f:
        comparisons = list(csv.DictReader(f))
    for spec in comparisons:
        name = spec["table"]
        left, right = (spec[k].split("/") for k in ("before", "after"))
        if spec["identical"] not in ("yes", "no") or len(left) != 4 or len(right) != 4:
            raise ValueError(f"Invalid pair {spec}")
        records = pair(rows, spec["model"], left[:3], right[:3], left[3],
                       require_identical=spec["identical"] == "yes", after_draft=right[3])
        if name != "-":
            dest = folder / (name + ".csv")
            if dest.parent != folder or dest.exists():
                raise ValueError(f"Invalid or repeated output {name}")
            export(dest, records)
    return len(comparisons)


def rebuild(folder, headers):
    labels = (here / "runs.txt").read_text().split()
    if not labels or len(set(labels)) != len(labels) or any(s.startswith("-") for s in labels):
        raise ValueError("Invalid or repeated run label")
    with (here / "builds.csv").open(newline="") as f:
        variants = [arg for r in csv.DictReader(f) for arg in ("--build", r["name"])]
    run("results.py", *labels, *variants, "--out", folder)
    comparisons = pairs(folder)
    skip = {"comparisons.csv"}
    for name, args in (("shapes.csv", []), ("payload.csv", ["--payload"])):
        if headers:
            with (folder / name).open("wb") as f:
                run("shapes.py", *args, stdout=f)
        else:
            skip.add(name)
    expected = {f.name for f in here.glob("*.csv")} - skip
    actual = {f.name for f in folder.glob("*.csv")}
    changed = sorted(name for name in expected & actual if (folder / name).read_bytes() != (here / name).read_bytes())
    if expected != actual or changed:
        raise ValueError(f"Missing {sorted(expected - actual)}, extra {sorted(actual - expected)}, changed {changed}")
    run("report.py", folder, "--check", "--out", here / "compare.html")
    print(f"{len(labels)} run labels, {comparisons} paired comparisons, {len(actual)} identical tables and a matching report.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headers", action="store_true", help="also read GGUF headers, including Q4_K_M and Q8_0 on T7")
    with tempfile.TemporaryDirectory(prefix="agb-check-") as tmp:
        rebuild(Path(tmp), parser.parse_args().headers)
