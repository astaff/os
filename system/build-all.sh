#!/usr/bin/env bash
# End-to-end timed release build of the MacBook (M1-M4) NixOS image & Stage 2 boot.bin:
#   1. Build NixOS system toplevel + Stage 2 boot.bin (with embedded initramfs)
#   2. Pack os-rootfs.img.zst + os-rootfs.json
#
# Usage:
#   ./system/build-all.sh [options]
#     --out <dir>            Output bundle directory (default: ./build/release)
#     --stage1 <path>        Optional Stage 1 m1n1.macho override (default: canonical unpadded aura-boot.macho from nixos-aurora)
#     --sources-cache <dir>  Cache dir for pinned upstream sources staged into ~/os/src/{linux,mesa,aura,llama.cpp}
#     --with-qwen4           Pre-bake verified 38.3 GB Qwen4-35B-A3B-UD-Q4_K_XL weights into the image
#     --qwen4-dir <dir>      Local directory containing Qwen4-35B-A3B-UD-Q4_K_XL GGUFs (implies --with-qwen4)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

OUT_ROOT="$ROOT_DIR/build/release"
STAGE1_PATH=""
SOURCES_CACHE=""
WITH_QWEN4=0
QWEN4_DIR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_ROOT="$2"; shift 2 ;;
    --stage1) STAGE1_PATH="$2"; shift 2 ;;
    --sources-cache) SOURCES_CACHE="$2"; shift 2 ;;
    --with-qwen4) WITH_QWEN4=1; shift ;;
    --qwen4-dir) WITH_QWEN4=1; QWEN4_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

OUT_ROOT="$(realpath -m -- "$OUT_ROOT")"
case "$OUT_ROOT/" in
  "$SCRIPT_DIR/"*)
    echo "[build-all] ERROR: --out ($OUT_ROOT) must not reside inside flake directory $SCRIPT_DIR" >&2
    exit 1
    ;;
esac
if [ -n "$SOURCES_CACHE" ]; then
  SOURCES_CACHE="$(realpath -m -- "$SOURCES_CACHE")"
  case "$SOURCES_CACHE/" in
    "$SCRIPT_DIR/"*)
      echo "[build-all] ERROR: --sources-cache ($SOURCES_CACHE) must not reside inside flake directory $SCRIPT_DIR" >&2
      exit 1
      ;;
  esac
  mkdir -p "$SOURCES_CACHE"
fi
if [ -n "$STAGE1_PATH" ]; then
  STAGE1_PATH="$(realpath -e -- "$STAGE1_PATH")"
  STAGE1_TMP="$(mktemp "${TMPDIR:-/var/tmp}/m1n1-stage1.XXXXXX")"
  trap 'rm -f "$STAGE1_TMP"' EXIT
  cp -f "$STAGE1_PATH" "$STAGE1_TMP"
fi
mkdir -p "$OUT_ROOT"
T_START="$(date +%s)"

# 1. Scrubbed OEM NixOS toplevel + Stage 2 boot.bin (never reads local host.json)
t0="$(date +%s)"
cd "$SCRIPT_DIR"
OEM_TOP="$(nix build \
  --option extra-substituters "https://pkgs.aurorasilicon.org/nixos-aurora/cache https://cache.numtide.com" \
  --option extra-trusted-public-keys "aurora-nixos-1:ZxmPNEWsrzgXai+W+dlTE8cachb1xaatfXKK8X8go14= niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g=" \
  --no-link --print-out-paths \
  path:.#nixosConfigurations.oem.config.system.build.toplevel)"
OEM_BOOT="$(nix build \
  --option extra-substituters "https://pkgs.aurorasilicon.org/nixos-aurora/cache https://cache.numtide.com" \
  --option extra-trusted-public-keys "aurora-nixos-1:ZxmPNEWsrzgXai+W+dlTE8cachb1xaatfXKK8X8go14= niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g=" \
  --no-link --print-out-paths \
  path:.#packages.aarch64-linux.oem-boot-bin)"
if [ -z "$STAGE1_PATH" ]; then
  AURA_PKG="$(nix build \
    --option extra-substituters "https://pkgs.aurorasilicon.org/nixos-aurora/cache https://cache.numtide.com" \
    --option extra-trusted-public-keys "aurora-nixos-1:ZxmPNEWsrzgXai+W+dlTE8cachb1xaatfXKK8X8go14= niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g=" \
    --no-link --print-out-paths \
    path:.#nixosConfigurations.oem.config.aurora.hardware.packages.aura)"
  STAGE1_PATH="$AURA_PKG/share/aura/stage1/aura-boot.macho"
  STAGE1_TMP="$(mktemp "${TMPDIR:-/var/tmp}/m1n1-stage1.XXXXXX")"
  trap 'rm -f "$STAGE1_TMP"' EXIT
  cp -f "$STAGE1_PATH" "$STAGE1_TMP"
fi
T_BUILD=$(( $(date +%s) - t0 ))

# 2. Flat bundle directory (boot.bin, [m1n1.macho], os-rootfs.img.zst, os-rootfs.json, SHA256SUMS)
#    matching `make-dmg.sh --bundle-dir <dir>` on macOS.
t0="$(date +%s)"
IMG_ARGS=(--system "$OEM_TOP" --boot-bin "$OEM_BOOT" --with-sources)
[ -n "$STAGE1_PATH" ] && IMG_ARGS+=(--stage1 "$STAGE1_TMP")
[ -n "$SOURCES_CACHE" ] && IMG_ARGS+=(--sources-cache "$SOURCES_CACHE")
[ "$WITH_QWEN4" = "1" ] && IMG_ARGS+=(--with-qwen4)
[ -n "$QWEN4_DIR" ] && IMG_ARGS+=(--qwen4-dir "$QWEN4_DIR")
"$SCRIPT_DIR/build-image.sh" "${IMG_ARGS[@]}" --out "$OUT_ROOT"

install -m644 "$OEM_BOOT" "$OUT_ROOT/boot.bin"
SUM_FILES=(boot.bin)
if [ -n "$STAGE1_PATH" ]; then
  install -m644 "$STAGE1_TMP" "$OUT_ROOT/m1n1.macho"
  SUM_FILES+=(m1n1.macho)
fi
SUM_FILES+=(os-rootfs.img.zst os-rootfs.json)
(
  cd "$OUT_ROOT"
  sha256sum "${SUM_FILES[@]}" > SHA256SUMS
  sha256sum -c SHA256SUMS
)
T_ROOTFS=$(( $(date +%s) - t0 ))

T_TOTAL=$(( $(date +%s) - T_START ))
cat <<EOF

=== Full Build Timing Summary ===
  NixOS + boot.bin: ${T_BUILD}s
  Rootfs image:     ${T_ROOTFS}s
  Total wall-clock: ${T_TOTAL}s
  Output:           $OUT_ROOT
EOF
