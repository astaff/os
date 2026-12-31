#!/usr/bin/env python3
"""Rebuild Blood specializations against one resident Muse or Qwen matrix and two references."""
import argparse
import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import random
import resource
import shutil
import statistics
import subprocess
import tempfile
import time

from build import blood, bin_dir, freeze_package, here, keep_package, native_inputs, require_build
from run import environment, lab


shapes = {"muse": (4, 6656, 19968), "muse-pack": (14, 6656, 19968),
          "muse-output": (14, 6656, 202048), "muse-query": (14, 6656, 4096),
          "muse-down": (14, 19968, 6656), "gate4": (4, 2048, 512), "gate5": (5, 2048, 512),
          "down5": (5, 512, 2048), "down6": (6, 512, 2048)}


def specialization(matrix, tokens):
    bits, k, n = shapes[matrix]
    return (40 + bits if tokens >= 32 else bits, k, n)


def emit(lib, mesa, groups, shape, m, *, scan=False, reduction=None, with_pack=False):
    """Only a probe sweep may override the compiled launch policy."""
    u = c.c_uint32
    lib.agb_plan.argtypes = [u] * 5
    lib.agb_plan.restype = u
    lib.agb_source.argtypes = [u] * 4 + [c.c_void_p, c.c_size_t]
    lib.agb_source.restype = c.c_uint64
    bits, k, n = shape
    selected = lib.agb_plan(mesa, bits, k, n, m)
    if lib.blood_last_trap_code() or (groups and selected != groups and not scan):
        raise ValueError("unexpected Blood dispatch selection")
    groups = groups or selected
    if not groups:
        raise ValueError("this policy delegates to the stock kernel on this driver")
    buf = c.create_string_buffer(16384)
    if reduction is not None:
        if not scan or bits not in (5, 6) or reduction not in (8, 16, 32):
            raise ValueError("only direct Q5_K or Q6_K scans can vary lanes per row")
        lib.agb_direct_source.argtypes = [u] * 5 + [c.c_void_p, c.c_size_t]
        lib.agb_direct_source.restype = c.c_uint64
        size = lib.agb_direct_source(mesa, bits, k, groups, reduction, buf, len(buf))
    else:
        size = lib.agb_source(mesa, bits, k, groups, buf, len(buf))
    if lib.blood_last_trap_code() or not 0 < size < len(buf) or buf[size] != b"\0":
        raise ValueError("failed to emit bounded shader source")
    source = buf.raw[:size]
    if bits == 14 or (bits in (45, 46) and m >= 32):
        producer = (16, k, 4) if bits == 14 else (48, 256, 8)
        size = lib.agb_source(mesa, *producer, buf, len(buf))
        if lib.blood_last_trap_code() or not 0 < size < len(buf) or buf[size] != b"\0":
            raise ValueError("failed to emit producer")
        source = buf.raw[:size] + b"\n// end producer\n" + source
        if len(source) >= len(buf):
            raise ValueError("combined shaders too large")
    if with_pack:
        if bits not in (5, 6, 45, 46):
            raise ValueError("Unexpected activation pack for this matrix")
        size = lib.agb_source(mesa, 8, 256, 4, buf, len(buf))
        if lib.blood_last_trap_code() or not 0 < size < len(buf) or buf[size] != b"\0":
            raise ValueError("failed to emit activation pack")
        split = b"\n// end activation pack\n"
        if split in buf.raw[:size] or size + len(split) + len(source) >= 32768:
            raise ValueError("invalid activation pack size or delimiter")
        source = buf.raw[:size] + split + source
    lib.agb_rows.argtypes = [u] * 4
    lib.agb_rows.restype = u
    rows = (groups * 32 // reduction if reduction else lib.agb_rows(mesa, bits, k, groups))
    if lib.blood_last_trap_code():
        raise ValueError("failed to read the Blood launch geometry")
    return groups, rows, validate_rows(bits, k, groups, rows), source


def validate_rows(bits, k, groups, rows):
    """Bound the launch and return the reduction width for direct kernels."""
    if not 1 <= groups <= 16:
        raise ValueError("invalid workgroup size")
    if bits in (5, 6):
        if rows not in (groups, groups * 2, groups * 4):
            raise ValueError("invalid direct reduction width")
        return groups * 32 // rows
    if bits in (45, 46):
        allowed = (groups * 8,)
    elif bits == 4 and k == 2048:
        allowed = (groups, groups * 2)
    elif bits in (4, 14):
        allowed = (32,)
    else:
        raise ValueError("unexpected shader type")
    if rows not in allowed:
        raise ValueError("invalid row count for this kernel family")
    return 32


def edit(file, text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"policy changed, review sweep in {file}")
    file.write_text(text.replace(before, after))


def compare_sources(args, temp, mesa):
    # Freeze each edit before the benchmark so a concurrent save cannot
    # change a later repetition. Compile the policy once per directory.
    sources = {}
    preparation = {}
    snapshots = {}
    for i, path in enumerate(args.compare):
        start = time.perf_counter()
        folder = temp / str(i)
        folder.mkdir()
        snapshot = folder / "policy"
        snapshots[path.name] = (snapshot, freeze_package(path, snapshot))
        blood("policy", dest=folder, folder=snapshot, dev=args.dev, quiet=True)
        if (folder / "agx_policy.h").read_bytes() != (bin_dir / "agx_policy.h").read_bytes():
            raise ValueError(f"{path.name} changed the policy ABI, rebuild the host first")
        lib = c.CDLL(str(folder / "libagx_policy.so"))
        for groups in args.widths:
            shape = specialization(args.matrix, args.tokens)
            _, nrows, lanes, source = emit(lib, mesa, groups, shape, args.tokens, scan=True, with_pack=args.with_pack)
            sources[path.name, groups] = (nrows, lanes, source)
        preparation[path.name] = round(1000 * (time.perf_counter() - start), 3)
    return sources, preparation, snapshots


def sweep(args, proc, temp, mesa, rows, log):
    work = temp / "policy"
    if args.compare:
        sources, preparation, snapshots = compare_sources(args, temp, mesa)
        print(f"Prepared {len(preparation)} policy snapshots in {sum(preparation.values()):.1f} ms")
    elif args.scan:
        # Keep the Blood library resident and let its generator specialize
        # each launch width. Only the shader is recompiled in the worker.
        existing = c.CDLL(str(bin_dir / "libagx_policy.so"))
    elif not args.interactive:
        shutil.copytree(args.source, work)
        plan = (work / "plan.blood").read_text()
        dense = (work / "dense.blood").read_text()
    else:
        work = args.source
    # Keep old handles until this process exits. No live runtime is unloaded.
    versions = []
    trials = [None] * 64 if args.interactive else args.variants * args.repeat
    if args.scan or args.compare:
        random.Random(803).shuffle(trials)
    for i, variant in enumerate(trials):
        groups = unroll = 0
        reduction = None
        digest = None
        if args.compare:
            name, groups = variant
        elif args.scan:
            groups, reduction = variant
        elif args.interactive:
            try:
                if input("Save policy edits, then Enter to test or q to finish > ").strip() == "q":
                    break
            except EOFError:
                break
        else:
            groups, unroll = map(int, variant.split(":"))
            if groups not in (1, 2, 4, 8, 16) or unroll not in (1, 2, 4, 8):
                raise ValueError("expected groups:unroll, both powers of two up to 16:8")
            if args.matrix.startswith("muse"):
                bits, k, n = specialization(args.matrix, args.tokens)
                tag = "    if m == 0 || m > 8192 { return 0 }"
                edit(work / "plan.blood", plan, tag, tag +
                     f"\n    if bits == {bits} && k == {k} && n == {n} && m == 1 {{ return {groups} }}")
                edit(work / "dense.blood", dense, "let step: u32 = if groups == 1 { 2 } else { 1 }",
                     f"let step: u32 = {unroll}")
            else:
                if unroll != 1:
                    raise ValueError("expert variants use groups:1")
                bits, k, n = specialization(args.matrix, args.tokens)
                tag = "    if m == 0 || m > 8192 { return 0 }"
                edit(work / "plan.blood", plan, tag, tag +
                     f"\n    if bits == {bits} && k == {k} && n == {n} && m == {args.tokens} {{ return {groups} }}")
        start = time.perf_counter()
        try:
            if args.compare:
                built = start
                nrows, lanes, source = sources[name, groups]
                if args.keep_passing:
                    snapshot, digest = snapshots[name]
            elif args.scan:
                built = start
                lib = existing
            else:
                snapshot = work
                if args.keep_passing:
                    snapshot = temp / "compiler-input"
                    digest = freeze_package(work, snapshot)
                blood("policy", dest=temp, folder=snapshot, dev=args.dev, quiet=True)
                built = time.perf_counter()
                if (temp / "agx_policy.h").read_bytes() != (bin_dir / "agx_policy.h").read_bytes():
                    raise ValueError("policy ABI changed, rebuild the host first")
                version = (temp / "libagx_policy.so").rename(temp / f"v{i}.so")
                lib = c.CDLL(str(version))
                versions.append(lib)
            if not args.compare:
                shape = specialization(args.matrix, args.tokens)
                groups, nrows, lanes, source = emit(lib, mesa, groups, shape, args.tokens, scan=args.scan,
                                                   reduction=reduction, with_pack=args.with_pack)
        except (ValueError, subprocess.CalledProcessError) as exc:
            if not args.interactive:
                raise
            print(str(exc))
            continue
        proc.stdin.write(f"{groups} {nrows} {len(source)}\n".encode() + source)
        proc.stdin.flush()
        result = proc.stdout.readline().decode().strip().split()
        wall = 1000 * (time.perf_counter() - start)
        row = dict(groups=groups, lanes=lanes, rows_per_group=nrows, unroll=unroll or None, blood_ms=1000 * (built - start),
                   total_ms=wall, source_sha256=hashlib.sha256(source).hexdigest(), exact=False)
        if args.compare:
            row["candidate"] = name
            row["snapshot_ms"] = preparation[name]
        if result == ["REJECT"]:
            row["rejected"] = True
        elif len(result) == 9 and result[0] == "RESULT":
            _, compile_ms, stock, candidate, gprs, diffs, worst, error, missing = result
            row.update(missing_pairs=int(missing), shader_ms=float(compile_ms), stock_us=float(stock), candidate_us=float(candidate),
                       gprs=int(gprs), differences=int(diffs), worst_abs=float(worst), rel_l2=float(error),
                       exact=int(diffs) == 0 and float(error) < 0.005)
        else:
            raise RuntimeError(f"unexpected live GPU response {result}, see {log}")
        if digest is not None and row["exact"]:
            path = keep_package(snapshot, digest, lab / "policies")
            row["policy_sha256"] = digest
            print(f"Passing source saved in {path}", flush=True)
        rows.append(row)
        width = f"{lanes} lanes " if args.lanes else ""
        print(f"{row.get('candidate', '')} {width}{groups}:{unroll or '-'} {wall:.1f} ms".lstrip(),
              "pass" if row["exact"] else "reject",
              "stock", row.get("stock_us", "-"), "candidate", row.get("candidate_us", "-"), "us", flush=True)


def ranking(rows, repeat):
    """A source must pass every trial to be eligible. Never rewrite the policy."""
    by_source = {}
    for row in rows:
        key = (row["source_sha256"], row.get("candidate"), row["groups"], row.get("lanes"), row.get("rows_per_group"), row["unroll"])
        by_source.setdefault(key, []).append(row)
    result = []
    for (digest, *_), group in by_source.items():
        if len(group) < repeat or not all(row["exact"] for row in group):
            continue
        result.append(dict(groups=group[0]["groups"], lanes=group[0].get("lanes"), unroll=group[0]["unroll"],
                           rows_per_group=group[0].get("rows_per_group"),
                           candidate=group[0].get("candidate"), policy_sha256=group[0].get("policy_sha256"),
                           median_us=statistics.median(row["candidate_us"] for row in group),
                           stock_us=statistics.median(row["stock_us"] for row in group),
                           trials=len(group), source_sha256=digest))
    return sorted(result, key=lambda r: r["median_us"])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--variants", nargs="+", help="groups:unroll pairs, use unroll=1 for Qwen")
    ap.add_argument("--matrix", choices=shapes, default="muse")
    ap.add_argument("--tokens", type=int, choices=(1, 2, 3, 4, 32, 64, 128, 256, 512), default=1)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--interactive", action="store_true", help="read current policy on each Enter")
    ap.add_argument("--scan", action="store_true", help="sweep 1–16 SIMD groups using the already built Blood generator")
    ap.add_argument("--compare", nargs="+", type=Path, help="shuffle matched trials of trusted policy directories")
    ap.add_argument("--widths", nargs="+", type=int, choices=(1, 2, 4, 8, 16),
                    help="limit --scan or --compare to these SIMD group counts")
    ap.add_argument("--lanes", nargs="+", type=int, choices=(8, 16, 32),
                    help="also vary lanes per output row in a direct Q5_K or Q6_K --scan")
    ap.add_argument("--edge-ids", action="store_true", help="gate4 skip, repeated and strided routes")
    ap.add_argument("--capture", metavar="NAME", help="replay inputs recorded by capture.py")
    ap.add_argument("--dev", action="store_true")
    ap.add_argument("--label", default="live")
    ap.add_argument("--source", type=Path, metavar="DIR", help="use an independent policy for edits")
    ap.add_argument("--keep-passing", action="store_true",
                    help="save the source of each passing edit in the lab's policies directory")
    args = ap.parse_args()
    if args.source and (args.scan or args.compare):
        ap.error("Scans and comparisons supply their own sources.")
    if args.scan and args.keep_passing:
        ap.error("Scans use the loaded policy. Use --keep-passing with edits or comparisons.")
    args.source = (args.source or here / "policy").resolve()
    if not (args.compare or args.scan or (args.source / "package.blood").is_file()):
        ap.error("--source needs a Blood package directory")
    if args.matrix.startswith("muse") and args.tokens != 1:
        ap.error("Muse GEMV requires one token.")
    if args.matrix == "gate4" and not 2 <= args.tokens <= 4:
        ap.error("gate4 requires 2, 3 or 4 tokens.")
    if args.matrix != "gate4" and args.tokens == 3:
        ap.error("a three-token test requires gate4.")
    if args.widths and not (args.scan or args.compare):
        ap.error("--widths needs --scan or --compare")
    if args.lanes and (not args.scan or specialization(args.matrix, args.tokens)[0] not in (5, 6)):
        ap.error("--lanes needs --scan with gate5, down5 or down6 at 1, 2 or 4 tokens")
    args.widths = list(dict.fromkeys(args.widths or [1, 2, 4, 8, 16]))
    if args.compare:
        if args.scan or args.interactive or args.variants:
            ap.error("Use one of --compare, --scan, --interactive or --variants")
        if (len({p.name for p in args.compare}) != len(args.compare) or
                not all(p.name and (p / "package.blood").is_file() for p in args.compare)):
            ap.error("Use Blood policy directories with distinct names")
        args.variants = [(p.name, g) for p in args.compare for g in args.widths]
    elif args.scan:
        if args.dev or args.interactive or args.variants:
            ap.error("Use --scan on its own or with --matrix, --tokens, --edge-ids, --repeat and --label.")
        args.variants = [(g, lanes) for g in args.widths for lanes in dict.fromkeys(args.lanes or [None])]
    elif args.variants is None:
        args.variants = (["1:1", "1:2", "1:4", "2:1", "4:1", "8:1", "16:1"] if args.matrix.startswith("muse")
                         else ["1:1", "2:1", "4:1", "8:1"])
    if not 1 <= args.repeat * len(args.variants) <= 64:
        ap.error("choose 1 to 64 builds per session")
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        ap.error("expected a single label")
    if args.tokens >= 32 and not args.scan:
        native = require_build().get("native", {})
        if any(native.get(key) != value for key, value in native_inputs().items()
               if key in ("route_check.h", "recorder.inc", "dispatch.h")):
            ap.error("Worker and route format differ. Rebuild with build.py --verify first.")
    env = dict(environment("runtime", trace=True), GGML_AGX_NO_CACHE="1", GGML_AGX_NO_GLSL_CACHE="1",
               MESA_SHADER_CACHE_DISABLE="true")
    env.pop("GGML_AGX_GROUP_EXPERTS", None)  # Always measure against the direct path.
    mesa = 27 if env.get("GGML_AGX_AURORA27") else 26
    lock = Path.home() / "memo/results/benchmark.lock"
    if not lock.parent.is_dir():
        lock = lab / "benchmark.lock"
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    key = f"{args.matrix}-m{args.tokens}"
    metadata = {}
    if args.capture is not None:
        if args.edge_ids:
            ap.error("Captured routing IDs cannot be combined with --edge-ids.")
        import capture
        try:
            path, metadata = capture.read(args.capture, args.matrix, args.tokens)
        except (KeyError, OSError, ValueError) as exc:
            ap.error(str(exc))
        env["AGB_INPUTS"] = str(path)
        if not args.matrix.startswith("muse"):
            metadata["id_stride"] = 256
        key += "-capture-" + args.capture
    if args.edge_ids:
        if args.matrix != "gate4":
            ap.error("edge IDs need the gate4 matrix")
        env["AGB_EDGE_IDS"] = "1"
        key += "-edge"
    flavor = "compare" if args.compare else "scan" if args.scan else "dev" if args.dev else "release"
    name = lab / "logs" / f"{args.label}-{key}-{mesa}-{flavor}"
    name.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["timeout", "-k", "10", "1800" if args.interactive else "360",
           "taskset", "-c", env.get("AGX_CPUS", "0,5-15"), bin_dir / "live",
           os.environ["MUSE" if args.matrix.startswith("muse") else "QWEN"], args.matrix, str(args.tokens)]
    rows = []
    start = time.perf_counter()
    with lock.open("a") as guard:
        # Acquire the lock on our open file description so a queued run's
        # reported setup time only includes its own worker and model reads.
        fd = guard.fileno()
        if subprocess.run(["flock", "-w", os.getenv("AGX_BENCH_WAIT", "180"), str(fd)],
                          pass_fds=(fd,)).returncode:
            raise SystemExit(f"Could not acquire GPU lock {lock}")
        acquired = time.perf_counter()
        with tempfile.TemporaryDirectory(dir=lab) as temp, open(str(name) + ".log", "w") as log, \
                subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                 pass_fds=(fd,)) as proc:
            ready = b"STRIDED\n" if "id_stride" in metadata else b"CAPTURED\n" if metadata else b"READY\n"
            banner = proc.stdout.readline()
            args.with_pack = banner == ready.rstrip() + b"+PACK\n"
            if not args.with_pack and banner != ready:
                raise RuntimeError(f"worker not ready, see {name}.log")
            if not args.with_pack and args.keep_passing and args.matrix in ("gate5", "down5", "down6"):
                raise RuntimeError("Rebuild with build.py tests to include the candidate activation pack.")
            setup = time.perf_counter() - acquired
            sweep(args, proc, Path(temp), mesa, rows, log.name)
    if proc.returncode:
        raise SystemExit(f"live worker failed ({proc.returncode}), see {name}.log")
    record = dict(matrix=args.matrix, tokens=args.tokens, mesa=mesa, dev=args.dev, scan=args.scan, with_pack=args.with_pack,
                  edge_ids=args.edge_ids, build=env["AGB_BUILD_ID"][:12], lock_s=acquired - start,
                  setup_s=setup, repeat=1 if args.interactive else args.repeat, rows=rows, **metadata)
    with open(str(name) + ".json", "w") as out:
        json.dump(record, out, indent=2, allow_nan=False)
        out.write("\n")
    if rows:
        tested = [r["total_ms"] for r in rows if not r.get("rejected")]
        if tested:
            trial = "specialization" if args.scan or args.compare else "edit"
            print(f"Median {trial} through GPU check {statistics.median(tested):.1f} ms after {setup:.2f} s setup")
        ranks = ranking(rows, 1 if args.interactive else args.repeat)
        if not ranks:
            raise SystemExit("No candidate passed both references in every trial.")
        best = ranks[0]
        if best["policy_sha256"]:
            print("Saved policy for this kernel", lab / "policies" / best["policy_sha256"])
        tag = f" ({best['candidate']})" if best['candidate'] else ""
        reduction = f"{best['lanes']} lanes per row, " if args.lanes else ""
        units = "group" if best["groups"] == 1 else "groups"
        print(f"Fastest passing candidate{tag} used {best['groups']} {units}, {reduction}unroll {best['unroll'] or 'as built'}, "
              f"{best['median_us']:.3f} us vs {best['stock_us']:.3f} us reference over {best['trials']} trials.")


if __name__ == "__main__":
    main()
