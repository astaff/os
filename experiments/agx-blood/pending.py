#!/usr/bin/env python3
"""Audit push-constant addresses before buffer retirement, in a temporary private library."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import tempfile

import build
from chunks import measure
from parity import cases, extra
from run import environment, guarded, lab, reference_info
from server import check_server_log, save_result


def replace(src, old, new, count=1):
    if src.count(old) != count:
        raise ValueError(f"Review the CDM and DRM hooks for this llama.cpp revision at {old[:50]}")
    return src.replace(old, new)


def instrument(folder):
    manifest = build.require_build()
    if build.native_cache() != manifest["cache"]:
        raise ValueError("Rebuild the private backend before instrumenting it")
    drm, cdm, gemm = (build.local / f"agx-{unit}.cpp" for unit in ("drm", "cdm", "gemm"))
    source = replace(drm.read_text(), "struct agx_drm_device {",
                     '#include "trials/pending.hpp"\nstruct agx_drm_device {\n    PendingAddresses pending;')
    anchor = "static int agb_native_free("
    before, after = source.split(anchor)
    target = "    dev->bo_epoch.fetch_add(1, std::memory_order_release);"
    if not after.startswith("agx_drm_device * dev, agx_bo * bo)") or target not in after.split("\n}")[0]:
        raise ValueError("Review the unbind point")
    after = after.replace(target, "    dev->pending.before_unbind(bo->label, bo->gpu_va, bo->alloc_size);\n" + target, 1)
    declaration = ("void agb_watch(agx_drm_device *dev, const void *stream, const char *name, "
                   "const void *args, size_t size, uint64_t grid)")
    finish = "void agb_finish_watch(agx_drm_device *dev, const void *stream, bool submitted)"
    source = before + anchor + after + "\n" + declaration + " { dev->pending.record(stream, name, args, size, grid); }\n"
    source += finish + " { dev->pending.finish(stream, submitted); }\n"

    cmd = replace(cdm.read_text(), '#include "agx-compiler.h"',
                  '#include "agx-compiler.h"\n' + declaration + ";\n" + finish + ";\n")
    launch = "    s->stats.dispatches++;"
    prefix, body, suffix = cmd.split(launch)
    hook = "    agb_watch(s->dev, s, kernel->name.c_str(), push_args, push_bytes, "
    cmd = prefix + hook + "0);\n" + launch + body + hook + "geometry_va);\n" + launch + suffix
    for name in ("reset", "destroy"):
        point = "void agx_cdm_stream_" + name + "(agx_cdm_stream * s) {"
        cmd = replace(cmd, point, point + "\n    if (s) agb_finish_watch(s->dev, s, false);")
    point = "    s->in_flight_point = pt;"
    cmd = replace(cmd, point, "    agb_finish_watch(s->dev, s, true);\n" + point)
    point = "    const int ret = agx_drm_submit_cdm("
    cmd = replace(cmd, point, '    if (agb::enabled("AGB_NO_SUBMIT")) std::_Exit(87);\n' + point)
    # Keep the conversion address fixed to make the second historical growth reachable.
    fix = "if (agb::runtime || fixed_control) {"
    code = gemm.read_text()
    if code.count(fix) != 2 or code.index(fix) > code.index("static bool gemm_ensure_splitk_bo"):
        raise ValueError("Review the two GEMM allocators")
    code = code.replace(fix, 'if (agb::runtime || fixed_control || agb::enabled("AGB_PIN_CONVERSION")) {', 1)
    objects = {p.name: p for p in sorted(build.local.glob("*.cpp.o"))}
    for path, text in ((drm, source), (cdm, cmd), (gemm, code)):
        src = folder / path.name
        src.write_text(text)
        obj = src.with_suffix(".cpp.o")
        if obj.name not in objects:
            raise FileNotFoundError(path)
        build.run([build.cc, *build.cflags, "-O1", "-c", src, "-o", obj])
        objects[obj.name] = obj
    build.backend_link(list(objects.values()), dest=folder)
    lib = folder / "libggml-agx.so.1"
    # The negative controls do not have a submit path, even if the interception fails.
    test = (build.here / "workspace_test.cpp").read_text()
    test = replace(test, 'CHECK(agb::runtime || agb::enabled("GGML_AGX_FIXED_GEMM"));',
                   'CHECK(agb::runtime || agb::enabled("GGML_AGX_FIXED_GEMM") || agb::enabled("AGB_NO_SUBMIT"));')
    point = "        CHECK(!agx_cdm_submit(ctx.stream, true, nullptr));"
    test = replace(test, point, '        if (agb::enabled("AGB_NO_SUBMIT")) return 87;\n' + point)
    (folder / "test.cpp").write_text(test)
    build.run([build.cc, *build.cflags, folder / "test.cpp", lib, *build.link, "-o", folder / "test"])
    return hashlib.sha256(lib.read_bytes()).hexdigest()[:12]


def observe(log, expected=None):
    data = log.read_text()
    check_server_log(log)
    hits = re.findall(r"\[pending\] blocked buffer=(\S+) bytes=(\d+) kernel=(\S+) field=(\w+) "
                      r"offset=(\d+) interior=(\d+) launches=(\d+)", data)
    rows = re.findall(r"\[pending\] (submit|cancel) launches=(\d+) words=(\d+)", data)
    if expected:
        if len(hits) != 1 or hits[0][0] != expected or rows:
            raise RuntimeError(f"Expected one {expected} retirement before submission. See {log}")
        name, size, kernel, kind, offset, interior, count = hits[0]
        return dict(result="blocked", buffer=name, bytes=int(size), kernel=kernel, field=kind, offset=int(offset),
                    interior=int(interior), launches=int(count), recordings=0, words=0)
    if hits or not rows or any(r[0] != "submit" or not int(r[2]) for r in rows):
        raise RuntimeError(f"Expected clean submitted recordings. See {log}")
    return dict(result="pass", recordings=len(rows), launches=sum(int(r[1]) for r in rows),
                words=sum(int(r[2]) for r in rows))


def configure(folder, mode):
    env = environment(mode, trace=True)
    env["LD_LIBRARY_PATH"] = str(folder) + os.pathsep + env["LD_LIBRARY_PATH"]
    env.pop("GGML_AGX_FIXED_GEMM", None)
    env["GGML_AGX_HAZARD_CHECK"] = "1"
    return env


def workspace(folder, run, name, expected):
    env = configure(folder, "runtime" if name == "blood" else "control")
    if expected:
        env["AGB_NO_SUBMIT"] = "1"
        if name == "split":
            env["AGB_PIN_CONVERSION"] = "1"
    elif name == "fixed":
        env["GGML_AGX_FIXED_GEMM"] = "1"
    log = run / f"{name}.log"
    with log.open("x") as out:
        rc = guarded([folder / "test"], env, out, out, 60)
    if rc != (86 if expected else 0):
        raise RuntimeError(f"Unexpected result {rc} for {name}. See {log}")
    row = observe(log, expected)
    if not expected:
        want = f"PASS runtime={int(name == 'blood')} outputs=7676928 scratch_bytes=41943040"
        if row["recordings"] != 3 or want not in log.read_text():
            raise RuntimeError(f"Incomplete GPU check in {log}")
        row.update(outputs=7676928, scratch_bytes=41943040)
    return dict(case=name, **row)


def model_check(folder, run, args):
    model = args.model
    env = configure(folder, "both")
    qwen = model == "qwen"
    if qwen:
        env.update(GGML_AGX_W4_FUSE="63", GGML_AGX_FIXED_GEMM="1", GGML_AGX_STABLE_TOPK="1",
                   GGML_AGX_JOIN_SHARED_GATE="1", GGML_AGX_LIMIT_HC="1", GGML_AGX_PAIR_Q5="1",
                   GGML_AGX_Q4_OVERLAP="1", GGML_AGX_GROUP_EXPERTS="1",
                   OMP_PLACES="{5}:11:1", OMP_PROC_BIND="close", OMP_NUM_THREADS="11")
    case = "deep" if qwen else "long"
    m, n, args.prompt = (cases | extra)[case]
    cmd = ["llama-agx-logit-parity", "-m", env[model.upper()], "-ngl", "99", "-fa", "on",
           "-b", "2048", "-ub", "2048", "--kv-type", "f16", "-c", "8192",
           "--batch-m", str(m), "--n-tokens", str(n)]
    args.reference_mode = "control" if qwen else "installed"
    ref, meta = reference_info(args.reference + "-" + case, model, f"-m{m}-n{n}", cmd, args, env)
    target = run / f"{model}.txt"
    record = measure(cmd, target, ref, env, m, n, {})
    log = target.with_suffix(".log")
    if (record["verdict"] != "PASS" or record["mismatches"] or "prefill argmax differs" in log.read_text()
            or not re.search(r"worst_max_diff\s*:\s*0\.0+ \(at t=-1,", target.read_text())):
        raise RuntimeError(f"Output changed, see {target}")
    return dict(case=model, outputs=n * record["n_vocab"], reference=meta["label"],
                reference_sha256=meta["sha256"], **observe(log))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--label", required=True, help="fresh local run name")
    p.add_argument("--model", choices=("qwen", "muse"), help="also compare the long replay to a saved control")
    p.add_argument("--reference", help="label of the matching parity control, without case suffix")
    args = p.parse_args()
    mesa = 27 if os.getenv("GGML_AGX_AURORA27") else 26
    if bool(args.model) != bool(args.reference):
        p.error("Provide both --model and --reference or neither")
    if args.model and (args.model == "qwen") != (mesa == 27):
        p.error("Select Mesa 26 for Muse and Aurora 27 for Qwen")
    if not args.label or args.label in (".", "..") or Path(args.label).name != args.label:
        p.error("Choose a single directory name")
    run = lab / "logs" / args.label
    run.mkdir()
    checks = []
    with tempfile.TemporaryDirectory(dir=lab) as temp:
        folder = Path(temp)
        overlay = instrument(folder)
        for name, expected in (("growing", "gemm-x-f16-slc"), ("split", "gemm-splitk-slc"),
                               ("fixed", None), ("blood", None)):
            checks.append(workspace(folder, run, name, expected))
            print(checks[-1], flush=True)
        if args.model:
            checks.append(model_check(folder, run, args))
            print(checks[-1], flush=True)
    base = environment("both")["AGB_BUILD_ID"][:12]
    save_result(run / "pending.json", [dict(mesa=mesa, build=base, overlay=overlay, **r) for r in checks])


if __name__ == "__main__":
    main()
