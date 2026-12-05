#!/usr/bin/env python3
"""Build the pinned open AVD v5 tier-1 CM3 firmware, without a host cc wrapper."""
import argparse
import hashlib
import json
import pathlib
import struct
import subprocess

p = argparse.ArgumentParser()
p.add_argument("--source", type=pathlib.Path, required=True)
p.add_argument("--out", type=pathlib.Path, required=True)
p.add_argument("--clang", default="clang")
p.add_argument("--lld", default="ld.lld")
p.add_argument("--objcopy", default="llvm-objcopy")
a = p.parse_args()
a.out.mkdir(parents=True, exist_ok=True)
# LLVM LLD can place an orphan ARM.exidx before .vectors with the upstream
# script. Cortex-M3 requires its initial SP/reset vector at physical offset 0.
script = a.out / "avd-cm3-vectors-first.ld"
script.write_text("""SECTIONS {
  . = 0;
  .vectors 0 : { KEEP(*(.vectors)) }
  .text : { *(.text*) }
  .rodata : { *(.rodata*) }
  .data : { *(.data*) }
  .ARM.exidx : { *(.ARM.exidx*) }
}
""")
flags = ["-Wall", "-O2", "-nostdlib", "-mthumb", "-mcpu=cortex-m3",
         "--target=arm-none-eabi", "-DAVD_VER=5", "-DAVD_TIER=1"]
objects = []
for name in ("util", "irq", "avd"):
    obj = a.out / (name + ".o")
    subprocess.run([a.clang, *flags, "-c", "-o", str(obj),
                    str(a.source / "src" / (name + ".c"))], check=True)
    objects.append(str(obj))
elf = a.out / "avd-fw-v5-t1.elf"
binary = a.out / "avd-fw-v5-t1.bin"
subprocess.run([a.clang, *flags, "-fuse-ld=" + a.lld, "-T", str(script),
                "-o", str(elf), *objects], check=True)
subprocess.run([a.objcopy, "-O", "binary", "--strip-debug", "--pad-to=0x12000",
                str(elf), str(binary)], check=True)
data = binary.read_bytes()
sp, reset = struct.unpack("<II", data[:8])
if len(data) != 0x12000 or sp != 0x10012000 or not (reset & 1) or reset >= len(data):
    raise SystemExit("invalid Cortex-M3 vector table or firmware size")
record = {"source_revision": "220b1e70c9d7dcccbf66d5194e372300aa3c5a32",
          "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
          "initial_sp": hex(sp), "reset_vector": hex(reset),
          "status": "layout validated; hardware qualification required"}
(a.out / "manifest.json").write_text(json.dumps(record, indent=2) + "\n")
print(json.dumps(record))
