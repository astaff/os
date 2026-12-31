#!/usr/bin/env bash
# End-to-end timed release build of the M4 Max NixOS image & Stage 2 boot.bin:
#   1. Build NixOS system toplevel + Stage 2 boot.bin (with embedded initramfs)
#   2. Pack os-rootfs.img.zst + os-rootfs.json
#
# Usage:
#   ./system/build-all.sh [options]
#     --out <dir>            Output root (default: ./build/release)
#     --sources-cache <dir>  Reuse local git clones for ~/os/src/{linux,mesa,aura,llama.cpp}
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

OUT_ROOT="$ROOT_DIR/build/release"
SOURCES_CACHE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_ROOT="$2"; shift 2 ;;
    --sources-cache) SOURCES_CACHE="$2"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$OUT_ROOT"
T_START="$(date +%s)"

# 1. Scrubbed OEM NixOS toplevel + Stage 2 boot.bin (never reads local host.json)
t0="$(date +%s)"
cd "$SCRIPT_DIR"
nix build \
  --option extra-substituters "https://pkgs.aurorasilicon.org/nixos-aurora/cache https://cache.numtide.com" \
  --option extra-trusted-public-keys "aurora-nixos-1:ZxmPNEWsrzgXai+W+dlTE8cachb1xaatfXKK8X8go14= niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g=" \
  -o "$OUT_ROOT/result-toplevel" \
  path:.#nixosConfigurations.oem.config.system.build.toplevel
nix build \
  --option extra-substituters "https://pkgs.aurorasilicon.org/nixos-aurora/cache https://cache.numtide.com" \
  --option extra-trusted-public-keys "aurora-nixos-1:ZxmPNEWsrzgXai+W+dlTE8cachb1xaatfXKK8X8go14= niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g=" \
  --no-link --print-out-paths \
  path:.#packages.aarch64-linux.oem-boot-bin | xargs -I{} install -m644 {} "$OUT_ROOT/boot.bin"
T_BUILD=$(( $(date +%s) - t0 ))

# 2. Rootfs image
t0="$(date +%s)"
IMG_ARGS=(--system "$OUT_ROOT/result-toplevel" --boot-bin "$OUT_ROOT/boot.bin" --with-sources)
[ -n "$SOURCES_CACHE" ] && IMG_ARGS+=(--sources-cache "$SOURCES_CACHE")
"$SCRIPT_DIR/build-image.sh" "${IMG_ARGS[@]}" --out "$OUT_ROOT/rootfs"
T_ROOTFS=$(( $(date +%s) - t0 ))

T_TOTAL=$(( $(date +%s) - T_START ))
cat <<EOF

=== Full Build Timing Summary ===
  NixOS + boot.bin: ${T_BUILD}s
  Rootfs image:     ${T_ROOTFS}s
  Total wall-clock: ${T_TOTAL}s
  Output:           $OUT_ROOT
EOF
