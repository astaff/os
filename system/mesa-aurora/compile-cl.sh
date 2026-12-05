#!/usr/bin/env bash
# OpenCL C -> AGX3 binaries with the aurora fork's own tools (smoke test of the AGX3B
# compiler): mesa_clc (clang + LLVM-SPIRV) -> SPIR-V -> asahi_clc, which compiles every
# kernel for each of its targets (g13g g13x g17p g15s g16g) into OUT/NAME.{h,c}.
#
# usage: compile-cl.sh [-t TOOLS_DIR] KERNEL.cl OUT_DIR
#   TOOLS_DIR: a built asahi-tools output (default: nix build of this flake).
# Every entry point needs __attribute__((reqd_work_group_size(X,Y,Z))).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tools=
if [ "${1:-}" = -t ]; then tools=$2; shift 2; fi
[ $# -eq 2 ] || { sed -n '2,9p' "$0"; exit 2; }
src=$(realpath "$1"); out=$2
if [ -z "$tools" ]; then
    tools=$(nix build --no-link --print-out-paths "path:$here#asahi-tools")
fi
mkdir -p "$out"
out=$(realpath "$out")
name=$(basename "$src" .cl)
# Same frontend flags as the fork's libagx build (meson.build cl_args).
"$tools/bin/mesa_clc" -o "$out/$name.spv" "$src" -- \
    -cl-std=cl2.0 -D__OPENCL_VERSION__=200 -DHAVE___BUILTIN_FFS -DHAVE___BUILTIN_CLZ \
    -I"$tools/share/mesa-aurora/include/libcl"
"$tools/bin/asahi_clc" "$out/$name.spv" "$out/$name.h" "$out/$name.c" 2> "$out/asahi_clc.stderr"
grep -o 'libagx_[a-z0-9_]*\(g13g\|g13x\|g17p\|g15s\|g16g\)[a-z0-9_]*' "$out/$name.c" | sort -u || true
ls -l "$out"
