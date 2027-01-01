#!/usr/bin/env python3
"""Build-time offline GLSL specialization validator for libagx_policy.so."""
import concurrent.futures
import ctypes
from pathlib import Path
import subprocess
import sys
import tempfile


def main() -> None:
    artifact = Path(sys.argv[1]).resolve()
    kernels_dir = Path(sys.argv[2]).resolve()
    dll = ctypes.CDLL(str(artifact))
    u32 = ctypes.c_uint32
    dll.agb_source.argtypes = [u32, u32, u32, u32, ctypes.c_void_p, ctypes.c_size_t]
    dll.agb_source.restype = ctypes.c_uint64

    choices = [
        (4, 2048, 1),
        (4, 2048, 4),
        (4, 2048, 8),
        (44, 2048, 1),
        (44, 2048, 2),
        (44, 2048, 4),
        (44, 2048, 8),
        (55, 2048, 2),
        (4, 4096, 4),
        (4, 6656, 1),
        (4, 19968, 4),
        (5, 256, 4),
        (5, 2048, 2),
        (5, 512, 4),
        (5, 8192, 4),
        (6, 512, 4),
        (25, 2048, 2),
        (25, 512, 4),
        (26, 512, 4),
        (35, 256, 4),
        (36, 256, 4),
        (8, 256, 4),
        (14, 6656, 1),
        (14, 19968, 4),
        (16, 6656, 4),
        (16, 19968, 4),
        (32, 512, 4),
        (45, 2048, 2),
        (45, 512, 2),
        (46, 512, 2),
        (47, 2048, 2),
        (48, 256, 8),
        (49, 2048, 2),
        (65, 512, 8),
        (66, 512, 8),
    ]

    with tempfile.TemporaryDirectory() as tmp:
        sources: dict[bytes, Path] = {}
        buf = ctypes.create_string_buffer(16384)
        tested = 0

        def add(tag: str, n: int) -> None:
            nonlocal tested
            if dll.blood_last_trap_code() or not 0 < n < len(buf) or buf[n] != b"\0":
                raise ValueError(f"Invalid shader source for {tag}")
            sources.setdefault(buf.raw[:n], Path(tmp) / (tag + ".comp"))
            tested += 1

        for mesa in (26, 27):
            for bits, k, groups in choices:
                add(f"mesa{mesa}-q{bits}-k{k}-g{groups}", dll.agb_source(mesa, bits, k, groups, buf, len(buf)))

        if hasattr(dll, "agb_direct_source"):
            dll.agb_direct_source.argtypes = [u32, u32, u32, u32, u32, ctypes.c_void_p, ctypes.c_size_t]
            dll.agb_direct_source.restype = ctypes.c_uint64
            for bits, k in ((5, 2048), (5, 512), (6, 512)):
                for lanes in (8, 16, 32):
                    add(f"q{bits}-k{k}-l{lanes}", dll.agb_direct_source(27, bits, k, 4, lanes, buf, len(buf)))

        if hasattr(dll, "agb_gdn_source"):
            dll.agb_gdn_source.argtypes = [u32, u32, u32, u32, ctypes.c_void_p, ctypes.c_size_t]
            dll.agb_gdn_source.restype = ctypes.c_uint64
            gbuf = ctypes.create_string_buffer(32768)
            for mesa in (26, 27):
                gn = dll.agb_gdn_source(mesa, 128, 32, 16, gbuf, len(gbuf))
                if dll.blood_last_trap_code() or not 0 < gn < len(gbuf) or gbuf[gn] != b"\0":
                    raise ValueError(f"Invalid GDN shader source for mesa{mesa}")
                sources.setdefault(gbuf.raw[:gn], Path(tmp) / f"mesa{mesa}-gdn-s128-g32-t16.comp")
                tested += 1

        def compile_shader(item: tuple[bytes, Path]) -> None:
            source, path = item
            path.write_bytes(source)
            res = subprocess.run(
                [
                    "glslangValidator",
                    "-V",
                    "--target-env",
                    "vulkan1.3",
                    f"-I{kernels_dir}",
                    str(path),
                    "-o",
                    str(path.with_suffix(".spv")),
                ],
                cwd=tmp,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if res.returncode != 0:
                raise ValueError(f"Invalid shader {path.name}\n{res.stdout}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(compile_shader, sources.items()))
        print(f"PASS {len(sources)} distinct GLSL programs across {tested} specializations")


if __name__ == "__main__":
    main()
