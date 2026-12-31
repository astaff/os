#!/usr/bin/env bash
# End-to-end timed release build of the M4 Max NixOS image & Stage 2 boot.bin:
#   1. Build NixOS system toplevel + Stage 2 boot.bin (with embedded initramfs)
#   2. Pack os-rootfs.img.zst + os-rootfs.json
#
# Usage:
#   ./system/build-all.sh [options]
#     --out <dir>            Output root (default: ./build/release)
#     --sources-cache <dir>  Reuse local git clones for ~/os/src/{linux,mesa,aura,llama.cpp}
#     --with-qwen4           Pre-bake verified 51.6 GB Qwen4-35B-A3B-Q8_0 weights into the image
#     --qwen4-dir <dir>      Local directory containing Qwen4-35B-A3B-Q8_0 GGUFs (implies --with-qwen4)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

OUT_ROOT="$ROOT_DIR/build/release"
SOURCES_CACHE=""
WITH_QWEN4=0
QWEN4_DIR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT_ROOT="$2"; shift 2 ;;
    --sources-cache) SOURCES_CACHE="$2"; shift 2 ;;
    --with-qwen4) WITH_QWEN4=1; shift ;;
    --qwen4-dir) WITH_QWEN4=1; QWEN4_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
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
install -m644 "$OEM_BOOT" "$OUT_ROOT/boot.bin"
T_BUILD=$(( $(date +%s) - t0 ))

# 2. Rootfs image + release manifest
t0="$(date +%s)"
IMG_ARGS=(--system "$OEM_TOP" --boot-bin "$OUT_ROOT/boot.bin" --with-sources)
[ -n "$SOURCES_CACHE" ] && IMG_ARGS+=(--sources-cache "$SOURCES_CACHE")
[ "$WITH_QWEN4" = "1" ] && IMG_ARGS+=(--with-qwen4)
[ -n "$QWEN4_DIR" ] && IMG_ARGS+=(--qwen4-dir "$QWEN4_DIR")
"$SCRIPT_DIR/build-image.sh" "${IMG_ARGS[@]}" --out "$OUT_ROOT/rootfs"
rm -f "$OUT_ROOT/result-toplevel"

BOOT_SHA="$(sha256sum "$OUT_ROOT/boot.bin" | cut -d' ' -f1)"
BOOT_BYTES="$(stat -c '%s' "$OUT_ROOT/boot.bin")"
python3 - "$OUT_ROOT/rootfs/os-rootfs.json" "$OUT_ROOT/manifest.json" "$BOOT_BYTES" "$BOOT_SHA" <<'PY'
import json, sys
from pathlib import Path

rfs = json.loads(Path(sys.argv[1]).read_text())
manifest = {
    "toplevel": rfs["toplevel"],
    "boot_bin": "boot.bin",
    "boot_bin_bytes": int(sys.argv[3]),
    "boot_bin_sha256": sys.argv[4],
    "rootfs_zst": "rootfs/" + rfs["zst_file"],
    "rootfs_zst_bytes": rfs["zst_bytes"],
    "rootfs_zst_sha256": rfs["zst_sha256"],
    "rootfs_raw_bytes": rfs["raw_bytes"],
    "rootfs_raw_sha256": rfs["raw_sha256"],
    "qwen4_bundled": rfs.get("qwen4_bundled", False),
    "hex_bundled": rfs.get("hex_bundled", True),
    "touchid_enabled": rfs.get("touchid_enabled", True),
    "label": rfs["label"],
}
Path(sys.argv[2]).write_text(json.dumps(manifest, indent=2) + "\n")
PY
(
  cd "$OUT_ROOT"
  sha256sum boot.bin manifest.json rootfs/os-rootfs.json rootfs/os-rootfs.img.zst > SHA256SUMS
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
