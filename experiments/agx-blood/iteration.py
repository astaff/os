#!/usr/bin/env python3
"""Time distinct edits to the real project in a scratch directory."""
import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

import build
import run
from runtime_loop import check_gpu

# A small C++ control isolates the cost of a translation-unit boundary.
isolated_wait = """
#include <stdint.h>
extern "C" int32_t agb_os_wait(uint64_t, uint64_t, uint64_t);
extern "C" uint64_t agb_os_now_us();
extern "C" void agb_os_relax(uint32_t);
extern "C" int32_t isolated_wait(uint64_t dev, uint64_t p, uint64_t remaining) {
    if (!dev || !p) return -22;
    if (remaining > THRESHOLD) {
        uint64_t delay = remaining - 300;
        int rc = agb_os_wait(dev, p, (delay < 1000000 ? delay : 1000000) * 1000);
        if (rc != -62 && rc != -110) return rc ? rc : 1;
    }
    auto start = agb_os_now_us();
    for (int i=0; i<1024; ++i) {
        int rc = agb_os_wait(dev, p, 0);
        if (rc != -62 && rc != -110) return rc ? rc : 1;
        if (agb_os_now_us() - start >= 500) break;
        agb_os_relax(0);
    }
    int rc = agb_os_wait(dev, p, UINT64_MAX);
    return rc ? rc : 1;
}
"""


def elapsed(t):
    return round((time.perf_counter() - t) * 1000, 3)


def measure(tmp, reps, gpu):
    runtime = tmp / "runtime"
    policy = tmp / "policy"
    for folder in (runtime, policy):
        shutil.copytree(build.here / folder.name, folder)
    objects = sorted(build.local.glob("*.cpp.o"))
    cdm = build.local / "agx-cdm.cpp"
    others = [p for p in objects if p.name != cdm.name + ".o"]
    assert len(objects) == len(others) + 1
    src_runtime = (runtime / "queue.blood").read_text()
    src_policy = (policy / "plan.blood").read_text()
    src_cdm = cdm.read_text()
    assert "remaining_us > 500" in src_runtime and "m > 8192" in src_policy
    assert "subms_spin_us    = 600" in src_cdm
    devnull = subprocess.DEVNULL
    build.run([build.cc, "-O2", "-std=c++17", *build.includes, "-c", build.here / "test_runtime.cpp",
               "-o", tmp / "test.o"])
    results = []
    offset = 1 + time.monotonic_ns() % 1000
    for i in range(reps + 1):
        d = {}
        # Change input-dependent constants on every pass. No clean builds.
        (policy / "plan.blood").write_text(src_policy.replace("m > 8192", f"m > {8192-offset-i}"))
        t = time.perf_counter()
        build.blood("policy", dest=tmp, folder=policy, quiet=True)
        d["blood_policy_so"] = elapsed(t)
        (runtime / "queue.blood").write_text(src_runtime.replace("remaining_us > 500", f"remaining_us > {500+offset+i}"))
        t = time.perf_counter()
        build.blood("runtime", dest=tmp, folder=runtime, quiet=True)
        d["blood_archive"] = elapsed(t)
        build.backend_link(objects, tmp, tmp)
        d["blood_relinked"] = elapsed(t)
        build.run([build.cc, tmp / "test.o", tmp / "libagx_runtime.a", "-pthread", "-ldl",
                   "-o", tmp / "test"])
        build.run([tmp / "test"], stdout=devnull, timeout=10)
        d["blood_relinked_tested"] = elapsed(t)
        if gpu:
            env = run.environment("runtime", trace=True)
            env["LD_LIBRARY_PATH"] = f"{tmp}:{build.bin_dir}"
            d["release_lock"] = check_gpu(tmp, "queue", env)["queue_lock_ms"]
            d["blood_relinked_tested_gpu"] = round(elapsed(t) - d["release_lock"], 3)
        t = time.perf_counter()
        build.blood("runtime", dest=tmp, folder=runtime, quiet=True, dev=True)
        build.backend_link(objects, tmp, tmp)
        d["blood_dev_relinked"] = elapsed(t)
        build.run([build.cc, tmp / "test.o", tmp / "libagx_runtime.a", "-pthread", "-ldl",
                   "-o", tmp / "test"])
        build.run([tmp / "test"], stdout=devnull, timeout=10)
        d["blood_dev_relinked_tested"] = elapsed(t)
        if gpu:
            d["dev_lock"] = check_gpu(tmp, "queue", env)["queue_lock_ms"]
            d["blood_dev_relinked_tested_gpu"] = round(elapsed(t) - d["dev_lock"], 3)
        for verb in ("check", "test"):
            t = time.perf_counter()
            build.run(["blood", verb], cwd=runtime, stdout=devnull)
            d[f"blood_{verb}"] = elapsed(t)
        for what, code, objs in (
                ("cpp_isolated", isolated_wait.replace("THRESHOLD", str(500 + offset + i)), objects),
                ("cpp_cdm", src_cdm.replace("subms_spin_us    = 600", f"subms_spin_us    = {600+offset+i}"), others)):
            (tmp / "edit.cpp").write_text(code)
            t = time.perf_counter()
            build.run([build.cc, *build.cflags, "-c", tmp / "edit.cpp", "-o", tmp / "edit.o"])
            build.backend_link([*objs, tmp / "edit.o"], tmp)
            d[what + "_relinked"] = elapsed(t)
        if i:
            results.append(d)
    return results


def trial(name, reps, gpu):
    """Time real CLI invocations and leave the isolated edits available for inspection."""
    current = build.require_build()
    cmd = [sys.executable, "-B", build.here / "build.py"]
    start = time.perf_counter()
    build.run([*cmd, "--copy-to", name])
    copied = elapsed(start)
    dest = run.lab / "variants" / name
    size = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
    env = dict(os.environ, AGX_BUILD_VARIANT=name)
    for part in ("runtime", "policy"):
        shutil.copytree(build.here / part, dest / part)
    plan, queue = dest / "policy/plan.blood", dest / "runtime/queue.blood"
    policy, runtime = plan.read_text(), queue.read_text()
    tag = "    if bits == 4 && k == 2048 && n == 512 && m >= 2 && m <= 4"
    if policy.count(tag) != 1 or runtime.count("remaining_us > 500") != 1:
        raise SystemExit("Review the benchmark edits against the current Blood policy and runtime.")
    print(f"Copied {size} bytes in {copied:.1f} ms")
    edits = []
    for i in range(reps + 1):
        groups, threshold = (4, 1, 2)[i % 3], 501 + i
        line = f"    if mesa == 27 && bits == 4 && k == 2048 && n == 512 && m == 2 {{ return {groups} }}"
        plan.write_text(policy.replace(tag, line + "\n" + tag))
        queue.write_text(runtime.replace("remaining_us > 500", f"remaining_us > {threshold}"))
        row = dict(edit=i, warmup=i == 0, groups=groups, threshold_us=threshold)
        for part in ("policy", "runtime"):
            start = time.perf_counter()
            build.run([*cmd, part, "--dev", "--source", dest / part], env=env, stdout=subprocess.DEVNULL)
            row[part + "_ms"] = elapsed(start)
        edits.append(row)
    for part in ("policy", "runtime"):
        print(f"{part} median {statistics.median(r[part + '_ms'] for r in edits[1:]):.1f} ms")
    if current != build.require_build():
        raise SystemExit("The source build changed during the measurement.")
    log = run.lab / "logs" / name
    log.mkdir(parents=True, exist_ok=True)
    (log / "edits.json").write_text(json.dumps(dict(bytes=size, copy_ms=copied, rows=edits), indent=2) + "\n")
    if gpu:
        build.run([sys.executable, "-B", build.here / "run.py", "queue", "runtime",
                   "--trace", "--label", name], env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpu", action="store_true")
    parser.add_argument("--copy-to", metavar="NAME", help="measure partial builds in a new copy, then optionally check its queue")
    parser.add_argument("-r", type=int, default=7)
    args = parser.parse_args()
    if not 1 <= args.r <= 100:
        parser.error("Choose 1 to 100 distinct edits")
    if args.copy_to is not None:
        trial(args.copy_to, args.r, args.gpu)
        return
    with tempfile.TemporaryDirectory(dir=build.out) as tmp:
        results = measure(Path(tmp), args.r, args.gpu)
    output = build.out / "iteration.json"
    output.write_text(json.dumps(results, indent=2) + "\n")
    for key in results[0]:
        print(f"{key:32} {statistics.median(r[key] for r in results):8.3f} ms")
    print(output)


if __name__ == "__main__":
    main()
