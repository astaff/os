"""Measure demand paging of Qwen4's per-layer token embedding without changing the model."""
import ctypes as c
import hashlib
import json
import os
from pathlib import Path
import shutil
import time


class Params(c.Structure):
    _fields_ = [("no_alloc", c.c_bool), ("ctx", c.c_void_p)]


def library():
    lib = Path(shutil.which("llama-bench")).resolve().parents[1] / "lib/libggml-base.so"
    gguf = c.CDLL(str(lib))
    for name, result, args in [
        ("init_from_file", c.c_void_p, [c.c_char_p, Params]),
        ("get_n_tensors", c.c_int64, [c.c_void_p]),
        ("get_tensor_name", c.c_char_p, [c.c_void_p, c.c_int64]),
        ("get_tensor_type", c.c_int, [c.c_void_p, c.c_int64]),
        ("get_tensor_ne", c.POINTER(c.c_int64), [c.c_void_p, c.c_int64]),
        ("find_tensor", c.c_int64, [c.c_void_p, c.c_char_p]),
        ("get_data_offset", c.c_size_t, [c.c_void_p]),
        ("get_tensor_offset", c.c_size_t, [c.c_void_p, c.c_int64]),
        ("get_tensor_size", c.c_size_t, [c.c_void_p, c.c_int64]),
        ("free", None, [c.c_void_p]),
    ]:
        fn = getattr(gguf, "gguf_" + name)
        fn.restype, fn.argtypes = result, args
    gguf.ggml_type_name.argtypes = [c.c_int]
    gguf.ggml_type_name.restype = c.c_char_p
    return gguf


def region(path, *, standalone=False):
    """Look up the embedding in shard 2 of the two Qwen4 packagings tested here."""
    shard = path.with_name(path.name.replace("-00001-of-", "-00002-of-"))
    gguf = library()
    ctx = gguf.gguf_init_from_file(os.fsencode(shard), Params(True, None))
    if not ctx:
        raise ValueError(f"Cannot read GGUF metadata in {shard}")
    try:
        index = gguf.gguf_find_tensor(ctx, b"per_layer_token_embd.weight")
        if index < 0:
            raise ValueError(f"Missing per-layer embedding in {shard}")
        if standalone and gguf.gguf_get_n_tensors(ctx) != 1:
            raise ValueError(f"Expected a PLE-only GGUF in {shard}")
        # GGML_TYPE_IQ4_NL, the exact padded table used by these three models.
        dims = tuple(gguf.gguf_get_tensor_ne(ctx, index)[:4])
        if gguf.gguf_get_tensor_type(ctx, index) != 20 or dims != (128, 160003584, 1, 1):
            raise ValueError(f"Unexpected PLE layout in {shard}")
        offset = gguf.gguf_get_data_offset(ctx) + gguf.gguf_get_tensor_offset(ctx, index)
        size = gguf.gguf_get_tensor_size(ctx, index)
        if offset + size > shard.stat().st_size:
            raise ValueError("Truncated embedding tensor")
        return shard, offset, size
    finally:
        gguf.gguf_free(ctx)


def warm(path, *, digest=False):
    """Sequentially read just the mapped region once, leaving clean, evictable cache pages."""
    shard, offset, size = region(path)
    start = time.monotonic()
    buf = memoryview(bytearray(8 << 20))
    h = hashlib.sha256() if digest else None
    left = size
    with shard.open("rb", buffering=0) as f:
        f.seek(offset)
        while left:
            n = f.readinto(buf[:left])
            if not n:
                raise EOFError(shard)
            if h:
                h.update(buf[:n])
            left -= n
    result = {"bytes": size, "offset": offset, "seconds": time.monotonic() - start}
    if h:
        result["sha256"] = h.hexdigest()
    return result


def identity(path):
    shard, offset, size = region(path)
    st = shard.stat()
    return dict(path=str(shard.resolve()), file_size=st.st_size, mtime=st.st_mtime_ns,
                offset=offset, bytes=size)


def verified_local(model):
    """Use only a table checked against this model since the last file change."""
    from run import lab
    if model not in ("q4", "q8"):
        raise ValueError("A PLE override is for the two archived Qwen variants only.")
    record = lab / "logs/ple-verified.json"
    if not record.exists():
        raise ValueError("Run python3 ple.py to verify the three PLE tensors first.")
    saved = json.loads(record.read_text())
    for key in ("qwen", model):
        if identity(Path(os.environ[key.upper()])) != saved[key]["source"]:
            raise ValueError(f"{key} changed since verification, rerun python3 ple.py")
    if saved["qwen"]["sha256"] != saved[model]["sha256"]:
        raise ValueError("Embedding hashes differ.")
    return region(Path(os.environ["QWEN"]), standalone=True)[0]


def verify():
    from run import lab
    result = {}
    region(Path(os.environ["QWEN"]), standalone=True)
    for key in ("qwen", "q4", "q8"):
        path = Path(os.environ[key.upper()])
        source = identity(path)
        data = warm(path, digest=True)
        if identity(path) != source:
            raise RuntimeError(f"{key} changed during verification")
        result[key] = dict(source=source, **data)
        print(key, data, flush=True)
    if len({(row["sha256"], row["bytes"]) for row in result.values()}) != 1:
        raise RuntimeError("PLE embeddings are different. No override is allowed.")
    target = lab / "logs/ple-verified.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(result, indent=2) + "\n")
    temp.replace(target)


if __name__ == "__main__":
    verify()
