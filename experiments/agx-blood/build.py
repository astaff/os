#!/usr/bin/env python3
"""Build an isolated libggml-agx against the system's pinned ggml-base."""
import argparse
import concurrent.futures
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

here = Path(__file__).resolve().parent
root = here.parents[1]
out = root / "build/agx-blood"
variant = os.environ.get("AGX_BUILD_VARIANT", "")
if variant:
    if variant in (".", "..") or Path(variant).name != variant:
        raise SystemExit("AGX_BUILD_VARIANT must be a single directory name")
    out = out / "variants" / variant
bin_dir = out / "bin"
src = root / "src/llama.cpp"
agx = src / "ggml/src/ggml-agx"
local = out / "backend"
lib = Path(shutil.which("llama-bench")).resolve().parents[1] / "lib"
cc = os.environ.get("CXX", "g++")
stamp = bin_dir / "ready.json"
revision = "e46a94b117b6acefc86c16ed827e72a3c1e266c3"
includes = [f"-I{x}" for x in (bin_dir, here, local, agx, agx / "kernels", agx.parent, src / "ggml/include")]
cflags = ["-O3", "-std=gnu++17", "-fPIC", "-DNDEBUG", "-DGGML_SHARED", "-DGGML_BACKEND_BUILD",
          "-DGGML_BACKEND_SHARED", "-DGGML_SCHED_MAX_COPIES=4", "-Dggml_agx_EXPORTS",
          f'-DGGML_AGX_KERNEL_DIR="{agx}/kernels"', *includes]
link = [f"-L{lib}", "-lggml-base", f"-Wl,-rpath,{lib}", "-Wl,-rpath,$ORIGIN", "-pthread", "-ldl"]


def run(args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def hashes(files):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def native_inputs():
    # The command encoder and the shaders agree on more than C signatures,
    # e.g. the word offset and size of the routing metadata.
    return hashes([*sorted(here.glob("*.patch")), *sorted(here.glob("*.h")), *sorted(here.glob("*.inc"))])


def native_cache(directory=None):
    # Dependency files refer to absolute paths. Only a runtime relink can
    # reuse the objects directly. A full build in a copy regenerates them.
    directory = directory or local
    sources = sorted(directory.glob("*.cpp"))
    if not sources:
        raise SystemExit("Missing native sources. Run python3 build.py --verify.")
    return hashes([*sources, *sorted(directory.glob("*.h")), *(p.with_suffix(".cpp.o") for p in sources)])


def artifacts():
    products = [
        "libggml-agx.so.1", "libagx_runtime.a", "libagx_policy.so", "agx_policy.h", "agx_runtime.h",
        "lifecycle", "queue_test", "probe", "live", "test_runtime", "order_test", "workspace_test"]
    # Retain access to earlier measurements made before this probe existed.
    if (bin_dir / "bandwidth_test").is_file():
        products.append("bandwidth_test")
    if (bin_dir / "capture").is_file():
        products.append("capture")
    return hashes(bin_dir / name for name in products)


def require_build():
    if stamp.is_file():
        build = json.loads(stamp.read_text())
        try:
            if (build.get("revision") == revision and build.get("ggml") == str(lib)
                    and build.get("artifacts") == artifacts()):
                return build
        except FileNotFoundError:
            pass
    raise SystemExit("Private build missing, changed or incomplete. Run python3 build.py --verify first.")


def verify_shaders(artifact):
    """Catch shader generator errors on a host with no render device."""
    dll = ctypes.CDLL(str(artifact))
    u32 = ctypes.c_uint32
    dll.agb_source.argtypes = [u32] * 4 + [ctypes.c_void_p, ctypes.c_size_t]
    dll.agb_source.restype = ctypes.c_uint64
    # Cover both Mesa policies and all producer / consumer families.
    choices = [(4, 2048, 1), (4, 4096, 4), (4, 6656, 1), (4, 19968, 4),
               (5, 256, 4), (5, 2048, 2), (5, 512, 4), (5, 8192, 4), (6, 512, 4),
               (8, 256, 4), (14, 6656, 1), (14, 19968, 4), (16, 6656, 4),
               (16, 19968, 4), (32, 512, 4), (45, 2048, 2), (45, 512, 2),
               (46, 512, 2), (48, 256, 8)]
    with tempfile.TemporaryDirectory() as tmp:
        sources = {}
        buf = ctypes.create_string_buffer(16384)
        tested = 0

        def add(tag, n):
            nonlocal tested
            if dll.blood_last_trap_code() or not 0 < n < len(buf) or buf[n] != b"\0":
                raise ValueError(f"Invalid shader source for {tag}")
            sources.setdefault(buf.raw[:n], Path(tmp) / (tag + ".comp"))
            tested += 1

        for mesa in (26, 27):
            for bits, k, groups in choices:
                tag = f"mesa{mesa}-q{bits}-k{k}-g{groups}"
                add(tag, dll.agb_source(mesa, bits, k, groups, buf, len(buf)))
        if hasattr(dll, "agb_direct_source"):
            dll.agb_direct_source.argtypes = [u32] * 5 + [ctypes.c_void_p, ctypes.c_size_t]
            dll.agb_direct_source.restype = ctypes.c_uint64
            for bits, k in ((5, 2048), (5, 512), (6, 512)):
                for lanes in (8, 16, 32):
                    add(f"q{bits}-k{k}-l{lanes}", dll.agb_direct_source(27, bits, k, 4, lanes, buf, len(buf)))

        def compile_shader(item):
            source, path = item
            path.write_bytes(source)
            result = subprocess.run(["glslangValidator", "-V", "--target-env", "vulkan1.3",
                                     f"-I{agx / 'kernels'}", path, "-o", path.with_suffix(".spv")],
                                    cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if result.returncode:
                raise ValueError(f"Invalid shader {path.name}\n{result.stdout}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(compile_shader, sources.items()))
        print(f"PASS {len(sources)} distinct GLSL programs across {tested} specializations")


def blood(pkg, verify=False, dest=bin_dir, folder=None, same_abi=False, quiet=False, dev=False):
    runtime = pkg == "runtime"
    cwd = folder or here / pkg
    if verify:
        for verb in ("check", "lint", "test"):
            run(["blood", verb], cwd=cwd)
        if runtime:
            import linearity
            linearity.check(cwd)
    name = f"agx_{pkg}"
    extra = ["--emit", "staticlib", "--rt-prefix", "agbrt"] if runtime else ["--emit", "cdylib"]
    if dev:
        extra += ["--dev"]
    header = dest / f"{name}.h"
    artifact = dest / (f"lib{name}.a" if runtime else f"lib{name}.so")
    # Never truncate a library that a running inference process may have mapped.
    with tempfile.TemporaryDirectory(dir=dest) as d:
        tmp = Path(d)
        run(["blood", "build", name, *extra, "--emit-header", tmp / header.name,
             "-o", tmp / artifact.name], cwd=cwd, stdout=subprocess.DEVNULL if quiet else None)
        if verify and not runtime:
            verify_shaders(tmp / artifact.name)
        if not header.exists() or header.read_bytes() != (tmp / header.name).read_bytes():
            if same_abi:
                raise SystemExit("Header changed. Run python3 build.py for a full ABI rebuild.")
            (tmp / header.name).replace(header)
        (tmp / artifact.name).replace(artifact)


def prepare():
    rev = subprocess.check_output(["git", "-C", src, "rev-parse", "HEAD"], text=True).strip()
    if rev != revision:
        raise SystemExit(f"Unexpected llama.cpp checkout {rev}. Review backend.patch before updating.")
    if rev[:8] not in str(lib):
        raise SystemExit(f"Expected llama-cpp-agx built at {rev[:8]}, found {lib}")
    local.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        for ext in ("*.cpp", "*.h"):
            for path in agx.glob(ext):
                shutil.copyfile(path, Path(temp) / path.name)
        run(["patch", "--quiet", "--batch", "--fuzz=0", "-p1", "-i", here / "backend.patch"], cwd=temp)
        run(["patch", "--quiet", "--batch", "--fuzz=0", "-p4", "-i", here / "aurora27.patch"], cwd=temp)
        run(["patch", "--quiet", "--batch", "--fuzz=0", "-p4", "-i", here / "qsa-order.patch"], cwd=temp)
        for path in Path(temp).iterdir():
            target = local / path.name
            if not target.exists() or target.read_bytes() != path.read_bytes():
                shutil.copyfile(path, target)


def compile_unit(path):
    obj = local / (path.name + ".o")
    deps = obj.with_suffix(".d")
    if obj.exists() and deps.exists():
        files = [__file__, *deps.read_text().replace("\\\n", " ").split()[1:]]
        if all(Path(f).exists() and Path(f).stat().st_mtime_ns < obj.stat().st_mtime_ns for f in files):
            return obj
    print("Compiling", path.name, flush=True)
    run([cc, *cflags, "-MMD", "-MF", deps, "-c", path, "-o", obj])
    return obj


def backend_link(objects, dest=bin_dir, runtime_dir=bin_dir):
    run([cc, "-shared", "-Wl,-soname,libggml-agx.so.1", "-Wl,-z,defs", *objects,
         runtime_dir / "libagx_runtime.a", f"-L{bin_dir}", "-lagx_policy", *link,
         "-o", dest / "libggml-agx.so.1.new"])
    (dest / "libggml-agx.so.1.new").replace(dest / "libggml-agx.so.1")


def verify_retirement(runtime_dir):
    # Exercise the patched VA allocator and Blood archive together, including
    # an unbind failure. This executable never calls the system's ioctl.
    with tempfile.TemporaryDirectory(dir=out) as temp:
        probe = Path(temp) / "test_retire"
        run([cc, *cflags, "-UNDEBUG", "-O1", here / "test_retire.cpp",
             runtime_dir / "libagx_runtime.a", "-pthread", "-ldl", "-Wl,--wrap=ioctl", "-o", probe])
        sample = subprocess.run([probe], env=dict(os.environ, AGB_RUNTIME="1"),
                                timeout=10, text=True, stderr=subprocess.PIPE)
        if sample.returncode or sample.stderr.count("DRM_IOCTL_ASAHI_VM_BIND failed") != 1:
            raise SystemExit(f"Unexpected unbind test result ({sample.returncode}): {sample.stderr}")


def write_manifest(data):
    tmp = stamp.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(stamp)


def package_inputs(part, source=None):
    return hashes(sorted((source or here / part).glob("*.blood")))


def freeze_package(source, snapshot, part="policy"):
    """Compile a fixed copy of this self-contained, single-directory Blood package."""
    before = package_inputs(part, source)
    if "package.blood" not in before:
        raise ValueError(f"No package.blood in {source}")
    # Keep the compiler input path stable across edits. A fresh source
    # directory on each iteration discards Blood's incremental cache.
    snapshot.mkdir(exist_ok=True)
    current = package_inputs(part, snapshot)
    for name in current.keys() - before.keys():
        (snapshot / name).unlink()  # Only the temporary compiler copy.
    for name, digest in before.items():
        if current.get(name) != digest:
            shutil.copyfile(source / name, snapshot / name)
    if before != package_inputs(part, snapshot) or before != package_inputs(part, source):
        raise ValueError("Package changed while taking a snapshot. Save and retry.")
    return hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()


def keep_package(snapshot, digest, folder, part="policy"):
    """Publish the exact tested source without changing the active build."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / digest
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            stage = Path(tmp) / part
            if freeze_package(snapshot, stage, part) != digest:
                raise ValueError("Package changed before saving")
            try:
                stage.rename(target)
                return target
            except OSError:
                if not target.is_dir():
                    raise
    if target.is_symlink() or package_inputs(part, target) != package_inputs(part, snapshot):
        raise ValueError(f"Saved package changed at {target}. Refusing to overwrite it.")
    return target


def build_partial(args, inputs):
    """Test a Blood edit away from the libraries used by the current build."""
    header = f"agx_{args.part}.h"
    products = (["libagx_policy.so"] if args.part == "policy" else
                ["libagx_runtime.a", "test_runtime", "libggml-agx.so.1"])
    with tempfile.TemporaryDirectory(dir=out) as directory:
        dest = Path(directory)
        # same_abi compares the emitted header against this copy. Leave the
        # installed header's mtime intact so C++ units stay up to date.
        shutil.copyfile(bin_dir / header, dest / header)
        compile_all(args, dest)
        if inputs != package_inputs(args.part, args.source):
            raise SystemExit("Blood sources changed during compilation. Retry the partial build.")
        if not all((dest / name).is_file() for name in products):
            raise SystemExit("Partial build did not produce all expected files.")
        # A syntax error or failing test leaves the last good build usable.
        # Invalidate only during publication, in case a rename fails.
        write_manifest({})
        for name in products:
            (dest / name).replace(bin_dir / name)


def copy_build(name, manifest):
    """Create an independent trial without recompiling an unchanged C++ backend."""
    if not name or name in (".", "..") or Path(name).name != name:
        raise SystemExit("Use a single directory name for the new build.")
    target = root / "build/agx-blood/variants" / name
    if target.exists() or target.is_symlink():
        raise SystemExit(f"Build already exists at {target}")
    cached = native_cache()
    if manifest.get("cache") != cached:
        raise SystemExit("Native cache missing or changed. Run python3 build.py --verify before copying.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        candidate = Path(tmp) / "trial"
        for src, files in ((bin_dir, manifest["artifacts"]), (local, cached)):
            dest = candidate / src.name
            dest.mkdir(parents=True)
            for file in files:
                shutil.copy2(src / file, dest / file)
            if hashes(dest / file for file in files) != files:
                raise SystemExit(f"Copy failed verification for {src.name}")
        shutil.copy2(stamp, candidate / stamp.relative_to(out))
        candidate.rename(target)
    print(f"Copied the private build to {target}")
    print(f"Select it with AGX_BUILD_VARIANT={name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("part", nargs="?", choices=["all", "runtime", "policy", "tests"], default="all")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--dev", action="store_true", help="Blood development build for fast local checks")
    parser.add_argument("--copy-to", metavar="NAME", help="copy the current build to a new isolated variant")
    parser.add_argument("--source", type=Path, metavar="DIR", help="use a separate Blood package for a partial build")
    args = parser.parse_args()
    if args.source is not None:
        if args.part not in ("policy", "runtime") or not (args.source / "package.blood").is_file():
            parser.error("--source needs a policy or runtime build and a Blood package directory")
        args.source = args.source.resolve()
    bin_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("XDG_CACHE_HOME", str(out / "xdg-cache"))
    with (out / "build.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if args.copy_to is not None:
            if args.part != "all" or args.dev or args.verify:
                parser.error("Use --copy-to alone, then build the changed part in the copy.")
            copy_build(args.copy_to, require_build())
            return
        manifest = (dict(revision=revision, ggml=str(lib)) if args.part == "all" else require_build())
        native = native_inputs()
        if args.part != "all" and manifest.get("native") != native:
            raise SystemExit("Native interface changed. Run python3 build.py --verify before a partial build.")
        if args.part == "runtime" and manifest.get("cache") != native_cache():
            raise SystemExit("The native cache changed. Run python3 build.py --verify before relinking.")
        inputs = {part: package_inputs(part, args.source) for part in ("runtime", "policy")
                  if args.part in ("all", part)}
        if args.part in ("policy", "runtime"):
            build_partial(args, inputs[args.part])
        else:
            write_manifest({})
            compile_all(args, bin_dir)
        for part, before in inputs.items():
            if args.part == "all" and before != package_inputs(part):
                raise SystemExit("Blood sources changed during compilation. Rebuild before testing.")
            manifest[part] = dict(dev=args.dev, verified=args.verify, inputs=before)
        if args.part == "all":
            if native_inputs() != native:
                raise SystemExit("Native sources changed during compilation. Rebuild before testing.")
            manifest["native"] = native
            manifest["cache"] = native_cache()
        manifest["artifacts"] = artifacts()
        write_manifest(manifest)


def compile_all(args, dest):
    if args.part in ("all", "policy"):
        blood("policy", args.verify, dest=dest, folder=args.source, same_abi=args.part != "all", dev=args.dev)
    if args.part in ("all", "runtime"):
        blood("runtime", args.verify, dest=dest, folder=args.source, same_abi=args.part != "all", dev=args.dev)
    if args.part == "all":
        prepare()
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            objects = list(pool.map(compile_unit, sorted(local.glob("*.cpp"))))
        backend_link(objects)
    if args.part == "runtime":
        backend_link(sorted(local.glob("*.cpp.o")), dest=dest, runtime_dir=dest)
    if args.part in ("all", "tests", "runtime"):
        mock = out / "test_runtime.o"
        deps = [here / "test_runtime.cpp", bin_dir / "agx_runtime.h", Path(__file__)]
        if not mock.exists() or any(p.stat().st_mtime_ns >= mock.stat().st_mtime_ns for p in deps):
            run([cc, "-O2", "-std=c++17", *includes, "-c", here / "test_runtime.cpp", "-o", mock])
        run([cc, mock, dest / "libagx_runtime.a", "-pthread", "-ldl", "-o", dest / "test_runtime"])
        run([dest / "test_runtime"], timeout=10)
        if args.verify:
            verify_retirement(dest)
    if args.part in ("all", "tests"):
        for test in ["lifecycle", "capture"]:
            run([cc, "-O3", "-std=c++17", *includes, f"-I{src}/include", here / f"{test}.cpp",
                 f"-L{bin_dir}", "-l:libggml-agx.so.1", f"-L{lib}", "-lllama", *link, "-o", bin_dir / test])
        for test in ["probe", "queue_test", "live", "order_test", "workspace_test", "bandwidth_test"]:
            run([cc, "-O3", "-std=c++17", *includes, here / f"{test}.cpp",
                 f"-L{bin_dir}", "-l:libggml-agx.so.1", "-lagx_policy", *link, "-lggml-cpu", "-o", bin_dir / test])


if __name__ == "__main__":
    main()
