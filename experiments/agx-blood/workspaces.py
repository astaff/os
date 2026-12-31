#!/usr/bin/env python3
"""Trace GEMM growth or test the standalone fixed-address patch on the pinned branch."""
import argparse
import concurrent.futures
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import build
from chunks import measure
from parity import cases, extra
from run import environment, guarded, lab, reference_info
from server import check_server_log, save_result


def native_backend(folder, mesa):
    """Build the pinned checkout without the experimental backend or Blood libraries."""
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=build.src, text=True).strip()
    if revision != build.revision:
        raise ValueError("The native control requires the pinned checkout.")
    build.run(["git", "diff", "--exit-code", "--quiet", "HEAD", "--", "."], cwd=build.agx)
    for ext in ("*.h", "*.cpp"):
        for path in build.agx.glob(ext):
            shutil.copyfile(path, folder / path.name)
    patches = [build.here / "trials/stock-workspaces.patch"]
    if mesa == 27:
        patches.append(build.here / "aurora27.patch")
    for path in patches:
        build.run(["patch", "--quiet", "--batch", "--fuzz=0", "-p4", "-i", path], cwd=folder)
    flags = [flag for flag in build.cflags if flag not in build.includes]
    flags += [f"-I{path}" for path in (folder, build.agx, build.agx / "kernels",
                                       build.agx.parent, build.src / "ggml/include")]

    def compile_unit(path):
        obj = path.with_suffix(".o")
        build.run([build.cc, *flags, "-c", path, "-o", obj])
        return obj

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        objects = list(pool.map(compile_unit, sorted(folder.glob("*.cpp"))))
    lib = folder / "libggml-agx.so.1"
    build.run([build.cc, "-shared", "-Wl,-soname,libggml-agx.so.1", "-Wl,-z,defs", *objects,
               *build.link, "-o", lib])
    build.run([build.cc, *flags, "-DAGX_NATIVE_FIXED_WORKSPACES", build.here / "workspace_test.cpp",
               lib, *build.link, "-o", folder / "workspace_test"])
    if b"libagx_policy" in lib.read_bytes() or b"agb_submit" in lib.read_bytes():
        raise RuntimeError("Unexpected experimental runtime in the native control")
    return hashlib.sha256(lib.read_bytes()).hexdigest()


def native_test(folder, env, log):
    with log.open("w") as out:
        rc = guarded([folder / "workspace_test"], env, out, out, 60)
    check_server_log(log)
    data = log.read_text()
    if rc or not re.search(r"^PASS runtime=0 outputs=7676928 scratch_bytes=41943040$", data, re.M):
        raise RuntimeError(f"Native GEMM test failed. See {log}")
    print("Checked 7,676,928 outputs and 40 MiB of retired scratch, native library only.")


# This is a read-only observation in a temporary backend. Track the last
# workspace request per stream recording and reconstruct the previous growth
# rule. No mapping is freed or replaced in this code.
observer = r"""
static bool observed_workspace(bool accepted, bool split, size_t bytes, agx_cdm_stream *stream,
                               unsigned m, unsigned k, unsigned n) {
    if (!accepted) return false;
    struct State {
        agx_cdm_stream *stream;
        uint64_t recording, submits;
        size_t limit;
    };
    static thread_local State slots[2] = {};
    State &s = slots[split];
    const uint64_t recording = agx_cdm_stream_record_gen(stream);
    const uint64_t submits = agx_cdm_stream_submit_count(stream);
    const bool pending = s.stream == stream && s.recording == recording &&
                         s.submits == submits && !agx_cdm_is_empty(stream);
    if (bytes > s.limit) {
        const size_t next = agx_align_up(std::max<size_t>(bytes, 256u * 1024u), AGX_PAGE_SIZE);
        std::fprintf(stderr, "[workspace] %s %u %u %u %zu %zu %zu %d %llu %llu\n",
                     split ? "split" : "f16", m, k, n, bytes, s.limit, next, int(pending),
                     (unsigned long long) recording, (unsigned long long) submits);
        s.limit = next;
    }
    s.stream = stream;
    s.recording = recording;
    s.submits = submits;
    return true;
}
"""


def overlay(folder):
    if build.require_build()["cache"] != build.native_cache():
        raise ValueError("The native object cache changed.")
    source = build.local / "agx-gemm.cpp"
    text = source.read_text()
    pos = text.index("static bool gemm_ensure_x_f16_bo(")
    text = text[:pos] + observer + text[pos:]
    for call, arg, split, count in (("splitk", "sk_bytes", "true", 2), ("x_f16", "x_f16_B", "false", 1)):
        needle = f"gemm_ensure_{call}_bo(ctx, st, {arg})"
        if text.count(needle) != count:
            raise ValueError("Review the GEMM sites against this version of llama.cpp.")
        text = text.replace(needle, f"observed_workspace({needle}, {split}, {arg}, stream, desc.M, desc.K, desc.N)")
    src = folder / source.name
    src.write_text(text)
    obj = src.with_suffix(".cpp.o")
    build.run([build.cc, *build.cflags, "-c", src, "-o", obj])
    objects = sorted(build.local.glob("*.cpp.o"))
    if source.with_suffix(".cpp.o") not in objects:
        raise FileNotFoundError(source)
    build.backend_link([obj if p.name == obj.name else p for p in objects], dest=folder)
    return hashlib.sha256((folder / "libggml-agx.so.1").read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("case", nargs="?", choices=["deep", "edge4", "long"],
                   help="omit for the native model-free test")
    p.add_argument("--ubatch", type=int, choices=(512, 2048))
    p.add_argument("--mode", choices=["control", "both", "runtime", "native"], default="both",
                   help="native tests the isolated stock-workspaces.patch without Blood")
    p.add_argument("--reference", help="parity label without the case suffix")
    p.add_argument("--fixed-reference", action="store_true", help="reference from parity.py --fixed")
    p.add_argument("--label", required=True)
    p.add_argument("--build-only", action="store_true")
    args = p.parse_args()
    if not args.label or args.label in (".", "..") or Path(args.label).name != args.label:
        p.error("Specify a single directory name")
    native = args.mode == "native"
    if args.case and not (args.reference and args.ubatch):
        p.error("Replaying a model requires --reference and --ubatch")
    if not args.case and (not native or args.reference or args.ubatch or args.fixed_reference):
        p.error("Without a case, use --mode native and omit --reference, --ubatch and --fixed-reference")
    stock = "system" if os.getenv("GGML_AGX_AURORA27") else "installed"
    env = environment(stock if native else args.mode)
    env.update(GGML_AGX_W4_FUSE="42", GGML_AGX_W5_FUSE="2", GGML_AGX_HAZARD_CHECK="1",
               OMP_PLACES="{5}:11:1", OMP_PROC_BIND="close", OMP_NUM_THREADS="11")
    mesa = 27 if env.get("GGML_AGX_AURORA27") else 26
    run = lab / "logs" / args.label
    if not args.case:
        run.mkdir(parents=True, exist_ok=True)
        log = run / "native.test.log"
        if log.exists():
            p.error("Choose a fresh label for the native test")
        with tempfile.TemporaryDirectory(dir=lab) as folder:
            digest = native_backend(Path(folder), mesa)
            print("Standalone backend", digest, flush=True)
            if not args.build_only:
                env["LD_LIBRARY_PATH"] = folder
                native_test(Path(folder), env, log)
        return
    args.reference_mode = "system" if mesa == 27 else "installed"
    if args.fixed_reference:
        args.reference_mode = "control"
        env["GGML_AGX_FIXED_GEMM"] = "1"
    m, n, args.prompt = (cases | extra)[args.case]
    cmd = ["llama-agx-logit-parity", "-m", env["QWEN"], "-ngl", "99", "-fa", "on",
           "-b", "2048", "-ub", str(args.ubatch), "--kv-type", "f16", "-c", "8192",
           "--batch-m", str(m), "--n-tokens", str(n)]
    base = args.reference + "-" + args.case
    reference, meta = reference_info(base, "qwen", f"-m{m}-n{n}", cmd, args, env)
    target = run / f"{args.case}-{args.mode}.txt"
    with tempfile.TemporaryDirectory(dir=lab) as folder:
        binary = native_backend(Path(folder), mesa) if native else overlay(Path(folder))
        if args.build_only:
            print("Checked reference and backend", binary)
            return
        run.mkdir(exist_ok=True)
        if target.exists():
            p.error("Choose a new trace label")
        env["LD_LIBRARY_PATH"] = folder if native else folder + os.pathsep + env["LD_LIBRARY_PATH"]
        if native:
            env.pop("GGML_AGX_FIXED_GEMM", None)
            native_test(Path(folder), env, target.with_suffix(".test.log"))
        if args.mode == "control":
            env["GGML_AGX_FIXED_GEMM"] = "1"
        tag = dict(case=args.case, mesa=mesa, mode=args.mode,
                   build=build.revision[:12] if native else env["AGB_BUILD_ID"][:12],
                   overlay=binary[:12], ubatch=args.ubatch, reference=base, reference_sha256=meta["sha256"])
        summary = measure(cmd, target, reference, env, m, n, tag)
    traces = []
    fields = ("m", "k", "n", "required", "previous", "capacity", "pending", "recording", "submissions")
    log = target.with_suffix(".log").read_text()
    summary["prefill_match"] = "prefill argmax differs" not in log
    for line in log.splitlines():
        if line.startswith("[workspace] "):
            _, family, *values = line.split()
            row = dict(family=family, **dict(zip(fields, map(int, values), strict=True)))
            traces.append({**summary, **row})
            print(family, row["m"], row["previous"], "to", row["capacity"], "same recording", row["pending"])
    if native:
        summary.update(outputs=7676928, scratch_bytes=41943040,
                       patch=build.hashes([build.here / "trials/stock-workspaces.patch"])["stock-workspaces.patch"])
        save_result(target.with_suffix(".native.json"), summary)
    elif not traces:
        raise RuntimeError("The workload did not touch any observed workspace")
    else:
        save_result(target.with_suffix(".growth.json"), traces)
    exact = re.search(r"worst_max_diff\s*:\s*0\.0+ \(at t=-1,", target.read_text())
    if not exact or summary["verdict"] != "PASS" or summary["mismatches"] or not summary["prefill_match"]:
        raise SystemExit("The fixed workspace did not reproduce the reference scores.")
    print("Verified all", summary["n_vocab"] * n, "scores")


if __name__ == "__main__":
    main()
