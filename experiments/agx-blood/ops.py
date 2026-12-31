#!/usr/bin/env python3
"""Run the pinned llama.cpp CPU differential tester against the private backend."""
import argparse
import collections
import csv
import hashlib
import json
from pathlib import Path
import tempfile

import build
from run import environment, guarded, lab


# Only modify the case list and one CSV column in a scratch copy. Use the
# fork's normal tensor initialization, CPU reference, graph and tolerances.
cases = """
    if (std::getenv("AGB_TARGET_CASES")) {
        for (auto type : {GGML_TYPE_Q4_K, GGML_TYPE_Q5_K, GGML_TYPE_Q6_K}) {
            for (bool gate : {true, false}) {
                if ((type == GGML_TYPE_Q4_K && !gate) || (type == GGML_TYPE_Q6_K && gate)) continue;
                const int m = gate ? 512 : 2048, k = gate ? 2048 : 512;
                for (int n : {1, 2, 3, 4, 5, 63, 64, 65, 513}) {
                    if (type == GGML_TYPE_Q4_K && n > 5) continue;
                    test_cases.emplace_back(new test_mul_mat_id(type, GGML_TYPE_F32, 256, 8, gate, m, n, k,
                                                               0, n % 2 == 1, n == 3 || n == 65));
                }
                test_cases.emplace_back(new test_mul_mat_id_dup(type, GGML_TYPE_F32, 256, 8, gate, m, 2, k));
                if (type != GGML_TYPE_Q4_K) {
                    test_cases.emplace_back(new test_mul_mat_id_dup(type, GGML_TYPE_F32, 256, 8, gate, m, 64, k));
                }
            }
        }
        for (bool down : {false, true}) {
            const std::array<int64_t, 2> one = {1, 1};
            test_cases.emplace_back(new test_mul_mat(GGML_TYPE_Q4_K, GGML_TYPE_F32, down ? 6656 : 19968,
                                                     1, down ? 19968 : 6656, one, one));
        }
        return test_cases;
    }
"""


def tester():
    source = build.src / "tests/test-backend-ops.cpp"
    body = source.read_text()
    start = ("static std::vector<std::unique_ptr<test_case>> make_test_cases_eval() {\n"
             "    std::vector<std::unique_ptr<test_case>> test_cases;")
    column = '            "supported",\n            "error_message",'
    if body.count(start) != 1 or body.count(column) != 1:
        raise RuntimeError("Review the case list and CSV printer against the pinned checkout")
    body = body.replace(start, start + cases).replace(column, '            "passed",\n' + column)
    digest = hashlib.sha256((str(build.lib) + body).encode()).hexdigest()[:16]
    exe = lab / ("test-backend-ops-" + digest)
    if not exe.is_file():
        with tempfile.TemporaryDirectory(dir=lab) as temp:
            path = Path(temp) / source.name
            path.write_text(body)
            binary = path.with_suffix("")
            build.run([build.cc, "-std=c++17", "-O1", "-DNDEBUG", "-DGGML_SHARED", "-DGGML_BACKEND_SHARED",
                       "-DGGML_USE_CPU", "-DGGML_USE_AGX", "-I" + str(build.src / "ggml/include"),
                       path, "-o", binary, "-L" + str(build.lib), "-lggml", "-lggml-cpu", *build.link])
            binary.replace(exe)
    return exe


def parse(path):
    with path.open() as stream:
        fields = None
        for row in csv.reader(stream):
            if "op_name" in row and "passed" in row:
                fields = row
                continue
            if fields is None or len(row) != len(fields):
                continue
            data = dict(zip(fields, row))
            if data.get("backend_name") == "AGX0":
                yield data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--label", default="ops")
    p.add_argument("--upstream", choices=["MUL_MAT_ID", "MUL_MAT", "TOP_K", "FLASH_ATTN_EXT", "SWIGLU"])
    p.add_argument("--build-only", action="store_true")
    args = p.parse_args()
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        p.error("Use a single label")
    env = environment("both", trace=True)
    binary = tester()
    if args.build_only:
        print(binary)
        return
    tag = args.upstream or "target"
    folder = lab / "logs" / args.label
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"ops-{tag}.csv"
    cmd = [binary, "test", "-b", "AGX0", "--output", "csv"]
    if args.upstream:
        cmd.extend(["-o", args.upstream])
    else:
        env["AGB_TARGET_CASES"] = "1"
    env["GGML_AGX_HAZARD_CHECK"] = "1"
    env["AGB_NO_PIN"] = "1"
    with path.open("w") as out, path.with_suffix(".log").open("w") as log:
        rc = guarded(cmd, env, out, log, 1800)
    groups = collections.defaultdict(collections.Counter)
    for row in parse(path):
        supported = row["supported"].lower() in ("1", "true")
        passed = row["passed"].lower() in ("1", "true")
        groups[row["op_name"]]["skip" if not supported else "pass" if passed else "fail"] += 1
    print(tag, dict(groups))
    counts = sum(groups.values(), collections.Counter())
    ok = not rc and not counts["fail"] and counts["pass"] and (args.upstream or counts["pass"] == 41)
    result = dict(returncode=rc, completed=bool(ok), suite=tag, tester=binary.name, groups=groups,
                  mesa=27 if env.get("GGML_AGX_AURORA27") else 26, build=env["AGB_BUILD_ID"][:12],
                  flags={k: v for k, v in env.items()
                         if (k.startswith("GGML_AGX_") or k == "AGB_NO_PIN") and v.isdigit()})
    path.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n")
    if not ok:
        raise SystemExit(f"Review the test log and CSV in {folder}")


if __name__ == "__main__":
    main()
