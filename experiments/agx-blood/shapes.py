#!/usr/bin/env python3
"""Count target shapes or the complete tensor payload using only GGUF headers."""
import argparse
import collections
import csv
import os
from pathlib import Path
import re
import sys

import ple


def tensors(root):
    shards = [root]
    if "-00001-of-" in root.name:
        count = int(root.stem[-5:])
        shards = [root.with_name(root.name.replace("-00001-of-", f"-{i:05}-of-")) for i in range(1, count + 1)]
    gguf = ple.library()
    for path in shards:
        ctx = gguf.gguf_init_from_file(os.fsencode(path), ple.Params(True, None))
        if not ctx:
            raise ValueError(f"Cannot parse {path}")
        try:
            for i in range(gguf.gguf_get_n_tensors(ctx)):
                name = gguf.gguf_get_tensor_name(ctx, i).decode()
                kind = gguf.gguf_get_tensor_type(ctx, i)
                dtype = gguf.ggml_type_name(kind).decode()
                shape = tuple(gguf.gguf_get_tensor_ne(ctx, i)[:4])
                size = gguf.gguf_get_tensor_size(ctx, i)
                yield name, dtype, shape, size
        finally:
            gguf.gguf_free(ctx)


def category(key, name):
    if name in ("token_embd.weight", "per_layer_token_embd.weight", "output.weight"):
        return name
    if key != "muse":
        if name.startswith("blk.40."):
            return "embedded draft"
        if re.fullmatch(r"blk\.(?:[0-9]|[1-3][0-9])\.ffn_(?:up|gate|down)_exps\.weight", name):
            return "routed experts"
    return "other target tensors"


def payload(key, root):
    sizes = collections.Counter()
    counts = collections.Counter()
    for name, _, _, size in tensors(root):
        group = category(key, name)
        sizes[group] += size
        counts[group] += 1
    for group, size in sizes.most_common():
        yield group, counts[group], size, round(size / (1 << 30), 4)


def inventory(key, root):
    result = collections.Counter()
    for name, dtype, (k, n, experts, _), size in tensors(root):
        if key == "muse":
            if dtype != "q4_K" or name == "token_embd.weight":
                continue
        elif category(key, name) != "routed experts":
            continue
        result[dtype, k, n, experts, size] += 1
    if key != "muse" and sum(result.values()) != 120:
        raise ValueError("Expected 40 target blocks with three expert tensors each")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="*", default=["muse", "qwen", "q4", "q8"])
    parser.add_argument("--payload", action="store_true", help="include embeddings and any embedded draft")
    options = parser.parse_args()
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["model", "group", "tensors", "bytes", "gib"] if options.payload else
                    ["model", "type", "k", "n", "experts", "bytes_each", "tensors", "total_mib"])
    for key in options.models:
        if key not in ("qwen", "muse", "q4", "q8"):
            parser.error(f"Unknown model {key}")
        root = Path(os.environ[key.upper()])
        if options.payload:
            for row in payload(key, root):
                writer.writerow([key, *row])
        else:
            for shape, count in sorted(inventory(key, root).items()):
                writer.writerow([key, *shape, count, round(shape[-1] * count / (1 << 20), 3)])
