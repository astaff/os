#!/usr/bin/env python3
"""Save local AGX kernel inputs from a fixed, public text for repeated tests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile

from build import bin_dir
from run import environment, guarded, lab

# The collector takes the named multiplication's inputs, before quantization,
# in token-major order. Muse and muse-pack work on the same projection.
widths = {"muse": (1,), "qwen": (1, 2, 3, 4, 32, 64, 128, 256, 512)}
keys = {"muse": ("muse", "muse-query", "muse-down", "muse-output"),
        "qwen": ("gate4", "gate5", "down5", "down6")}


def location(name):
    if not name or name in (".", "..") or Path(name).name != name:
        raise ValueError("Expected a single capture name.")
    return lab / "captures" / name


def info(path, matrix, m):
    """Check the layout before indexing the ID table. The worker checks it again."""
    dense = matrix.startswith("muse")
    k = (19968 if matrix == "muse-down" else 6656) if dense else (512 if matrix.startswith("down") else 2048)
    slots, xslots = (0 if dense else 8), (8 if k == 512 else 1)
    count = m * slots
    size = 20 + (k * xslots * m + count) * 4
    if path.stat().st_size != size:
        raise ValueError(f"Wrong capture size for {path.name}")
    data = path.read_bytes()
    if struct.unpack_from("<5I", data) != (0x31424741, k, xslots, m, slots):
        raise ValueError(f"Wrong capture layout for {path.name}")
    ids = struct.unpack_from(f"<{count}I", data, size - count * 4)
    if ids and (max(ids) >= 256 or any(len(set(ids[i:i+8])) != 8 for i in range(0, count, 8))):
        raise ValueError(f"Invalid expert assignments in {path.name}")
    return dict(sha256=hashlib.sha256(data).hexdigest(), assignments=count, distinct=len(set(ids)))


def read(name, matrix, tokens):
    directory = location(name)
    model = "muse" if matrix.startswith("muse") else "qwen"
    base = "muse" if matrix == "muse-pack" else matrix
    path = directory / f"{base}-m{tokens}.bin"
    details = json.loads((directory / "manifest.json").read_text())
    if details["model"] != model or details["model_file"] != Path(os.environ[model.upper()]).name:
        raise ValueError("Capture and model differ.")
    item = info(path, base, tokens)
    if details["files"].get(path.name) != item:
        raise ValueError("Capture digest or routing summary changed.")
    return path, dict(capture=name, inputs_sha256=item["sha256"], distinct_experts=item["distinct"])


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("model", choices=widths)
    ap.add_argument("--name", required=True)
    args = ap.parse_args()
    try:
        directory = location(args.name)
    except ValueError as exc:
        ap.error(str(exc))
    if directory.exists() or directory.is_symlink():
        ap.error("Select a fresh capture name.")
    env = environment("both")
    if not (bin_dir / "capture").is_file():
        ap.error("Build the capture tool with python3 -B build.py tests.")
    if args.model == "qwen":
        env.update(GGML_AGX_STABLE_TOPK="1", GGML_AGX_W4_FUSE="63" if env.get("GGML_AGX_AURORA27") else "42")
        if env.get("GGML_AGX_AURORA27"):
            env.update(GGML_AGX_LIMIT_HC="1", GGML_AGX_JOIN_SHARED_GATE="1", GGML_AGX_PAIR_Q5="1",
                       GGML_AGX_GROUP_EXPERTS="1", GGML_AGX_Q4_OVERLAP="1")
    model = env[args.model.upper()]
    # Use a fixed stimulus, so the fixture can never contain personal chat history.
    from parity import cases
    prompt = cases["long"][2]
    directory.parent.mkdir(parents=True, exist_ok=True)
    logs = lab / "logs"
    logs.mkdir(exist_ok=True)
    log = logs / f"capture-{args.name}.log"
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        root = Path(tmp)
        cmd = [bin_dir / "capture", model, args.model, root, prompt]
        with log.open("w") as out:
            rc = guarded(cmd, env, out, out, 360)
        if rc:
            raise SystemExit(f"Collector exited with {rc}. See {log}")
        from server import check_server_log
        check_server_log(log)
        files = {}
        for m in widths[args.model]:
            for matrix in keys[args.model]:
                if (matrix == "gate4" and m not in (2, 3, 4)) or (m == 3 and matrix != "gate4"):
                    continue
                p = root / f"{matrix}-m{m}.bin"
                files[p.name] = info(p, matrix, m)
        details = dict(model=args.model, model_file=Path(model).name, build=env["AGB_BUILD_ID"],
                       mesa=27 if env.get("GGML_AGX_AURORA27") else 26,
                       prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), files=files)
        (root / "manifest.json").write_text(json.dumps(details, indent=2) + "\n")
        root.rename(directory)
    print(f"Saved {len(files)} sets of model inputs in {directory}")


if __name__ == "__main__":
    main()
