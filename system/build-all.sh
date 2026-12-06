#!/usr/bin/env bash
# End-to-end timed rebuild of the M4 Max NixOS image from a clean checkout:
#   1. Compile pinned aurora-silicon/linux into system/j616c/kernel-prebuilt/
#   2. Assemble Stage 2 boot.bin (when --aura-stage2 is given)
#   3. Build NixOS system toplevel (pure flake evaluation)
#   4. Pack lite (and optionally full) os-rootfs.img.zst + os-rootfs.json
#
# Usage:
#   ./system/build-all.sh [options]
#     --out <dir>            Output root (default: ./build/release)
#     --linux-src <dir>      Reuse existing linux git checkout
#     --aura-stage2 <bin>    Path to aura_stage2.bin to assemble boot.bin
#     --sources-cache <dir>  Reuse local git clones for ~/os/src/{linux,mesa,aura,llama.cpp}
#     --weights-dir <dir>    Also build the full image with Inkling weights from <dir>
#     --skip-kernel          Skip kernel compile if system/j616c/kernel-prebuilt/ already exists
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

OUT_ROOT="$ROOT_DIR/build/release"
LINUX_SRC=""
AURA_STAGE2=""
SOURCES_CACHE=""
WEIGHTS_DIR=""
SKIP_KERNEL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_ROOT="$2"; shift 2 ;;
    --linux-src) LINUX_SRC="$2"; shift 2 ;;
    --aura-stage2) AURA_STAGE2="$2"; shift 2 ;;
    --sources-cache) SOURCES_CACHE="$2"; shift 2 ;;
    --weights-dir) WEIGHTS_DIR="$2"; shift 2 ;;
    --skip-kernel) SKIP_KERNEL=1; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$OUT_ROOT"
T_START="$(date +%s)"
T_KERNEL=0
T_BOOTBIN=0
T_TOPLEVEL=0
T_LITE=0
T_FULL=0

# 1. Kernel
if [ "$SKIP_KERNEL" = "0" ] || [ ! -f "$SCRIPT_DIR/j616c/kernel-prebuilt/kernel.release" ]; then
  t0="$(date +%s)"
  KARGS=()
  [ -n "$LINUX_SRC" ] && KARGS+=(--linux-src "$LINUX_SRC")
  "$SCRIPT_DIR/build-kernel.sh" "${KARGS[@]}"
  T_KERNEL=$(( $(date +%s) - t0 ))
fi

# 2. Stage 2 boot.bin (optional)
if [ -n "$AURA_STAGE2" ]; then
  t0="$(date +%s)"
  python3 "$SCRIPT_DIR/build-boot-bin.py" \
    --aura "$AURA_STAGE2" \
    --dtb "$SCRIPT_DIR/j616c/kernel-prebuilt/t6041-j616c.dtb" \
    --image-gz "$SCRIPT_DIR/j616c/kernel-prebuilt/Image.gz" \
    --bootargs-json "$SCRIPT_DIR/j616c/kernel-bootargs.json" \
    --out "$OUT_ROOT/boot.bin"
  T_BOOTBIN=$(( $(date +%s) - t0 ))
fi

# 3. NixOS toplevel (use path: so gitignored host.json + kernel-prebuilt/ are included)
t0="$(date +%s)"
cd "$SCRIPT_DIR"
nix build --extra-experimental-features "nix-command flakes" \
  -o "$OUT_ROOT/result-toplevel" \
  path:.#nixosConfigurations.j616c.config.system.build.toplevel
T_TOPLEVEL=$(( $(date +%s) - t0 ))

# 4. Lite image
t0="$(date +%s)"
IMG_ARGS=(--system "$OUT_ROOT/result-toplevel" --with-sources)
[ -n "$SOURCES_CACHE" ] && IMG_ARGS+=(--sources-cache "$SOURCES_CACHE")
"$SCRIPT_DIR/build-image.sh" "${IMG_ARGS[@]}" --out "$OUT_ROOT/lite"
T_LITE=$(( $(date +%s) - t0 ))

# 5. Full image (optional)
if [ -n "$WEIGHTS_DIR" ]; then
  t0="$(date +%s)"
  "$SCRIPT_DIR/build-image.sh" "${IMG_ARGS[@]}" --weights-dir "$WEIGHTS_DIR" --out "$OUT_ROOT/full"
  T_FULL=$(( $(date +%s) - t0 ))
fi

T_TOTAL=$(( $(date +%s) - T_START ))
cat <<EOF

=== Full Rebuild Timing Summary ===
  Kernel (linux):   ${T_KERNEL}s
  Stage 2 boot.bin: ${T_BOOTBIN}s
  NixOS toplevel:   ${T_TOPLEVEL}s
  Lite rootfs:      ${T_LITE}s
  Full rootfs:      ${T_FULL}s
  Total wall-clock: ${T_TOTAL}s
  Output:           $OUT_ROOT
EOF
