#!/usr/bin/env bash
# Build the pinned aurora-silicon/linux kernel for MacBook Pro 16" M4 Max (J616c / T6041)
# and populate system/j616c/kernel-prebuilt/ cleanly from the 5 documented recipe-*.config fragments.
#
# Usage:
#   ./system/build-kernel.sh [--linux-src <dir>] [--build-dir <dir>] [--jobs <N>]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
KERNEL_DIR="$SCRIPT_DIR/j616c/kernel"
OUT_DIR="$SCRIPT_DIR/j616c/kernel-prebuilt"

LINUX_SRC=""
BUILD_DIR="$ROOT_DIR/build/kernel"
JOBS="$(nproc)"

while [ $# -gt 0 ]; do
  case "$1" in
    --linux-src) LINUX_SRC="$2"; shift 2 ;;
    --build-dir) BUILD_DIR="$2"; shift 2 ;;
    --jobs|-j) JOBS="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,6p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

T0="$(date +%s)"

read -r OWNER REPO REV < <(python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
print(d["owner"], d["repo"], d["base"])
' "$KERNEL_DIR/kernel.json")

if [ -z "$LINUX_SRC" ]; then
  LINUX_SRC="$ROOT_DIR/build/src/linux"
  if [ ! -d "$LINUX_SRC/.git" ]; then
    echo "[build-kernel] cloning https://github.com/$OWNER/$REPO.git @ $REV"
    mkdir -p "$(dirname "$LINUX_SRC")"
    git init -q "$LINUX_SRC"
    git -C "$LINUX_SRC" remote add origin "https://github.com/$OWNER/$REPO.git"
    git -C "$LINUX_SRC" fetch --depth=1 origin "$REV"
    git -C "$LINUX_SRC" checkout -q FETCH_HEAD
  fi
fi

# Ensure rustup has rust-src for Rust kernel bindings (DRM_ASAHI / AGX3)
if command -v rustup >/dev/null 2>&1; then
  rustup default stable >/dev/null 2>&1 || true
  rustup component add rust-src >/dev/null 2>&1 || true
fi

KBUILD="$BUILD_DIR/obj"
KMODS="$BUILD_DIR/mods"
mkdir -p "$BUILD_DIR"

echo "[build-kernel] source: $LINUX_SRC ($OWNER/$REPO @ ${REV:0:12})"
echo "[build-kernel] jobs:   $JOBS"

# Apply any patches listed in kernel.json (idempotent if already applied)
python3 - "$KERNEL_DIR/kernel.json" "$KERNEL_DIR/patches" "$LINUX_SRC" <<'PATCH_PY'
import json, pathlib, subprocess, sys
spec = json.loads(pathlib.Path(sys.argv[1]).read_text())
pdir = pathlib.Path(sys.argv[2])
lsrc = pathlib.Path(sys.argv[3])
for pname in spec.get("patches", []):
    ppath = pdir / pname
    if not ppath.is_file():
        raise SystemExit(f"ERROR: missing kernel patch {ppath}")
    rev = subprocess.run(["git", "-C", str(lsrc), "apply", "--reverse", "--check", str(ppath)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if rev.returncode == 0:
        print(f"[build-kernel] patch already applied: {pname}")
        continue
    print(f"[build-kernel] applying patch: {pname}")
    subprocess.run(["git", "-C", str(lsrc), "apply", str(ppath)], check=True)
PATCH_PY

nix develop --extra-experimental-features "nix-command flakes" "path:$SCRIPT_DIR#default" -c bash -c '
set -euo pipefail
LINUX_SRC="$1"
KERNEL_DIR="$2"
KBUILD="$3"
KMODS="$4"
OUT_DIR="$5"
JOBS="$6"

cd "$LINUX_SRC"

export LIBCLANG_PATH="$(dirname "$(find /nix/store -maxdepth 3 -name libclang.so 2>/dev/null | head -n 1)")"
export LD_LIBRARY_PATH="$(dirname "$(find /nix/store -maxdepth 3 -name libcrypto.so.3 2>/dev/null | head -n 1)")${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
if [ -n "${NIX_RUST_BIN:-}" ]; then
  export PATH="${NIX_RUST_BIN}:$PATH"
fi
if [ -z "${RUST_LIB_SRC:-}" ] || [ ! -d "${RUST_LIB_SRC}" ]; then
  export RUST_LIB_SRC="$(rustc --print sysroot)/lib/rustlib/src/rust/library"
fi

echo "[build-kernel] rustc=$(rustc --version)"
echo "[build-kernel] RUST_LIB_SRC=$RUST_LIB_SRC"

if [ ! -x tools/aurora-bindgen/build/bin/bindgen ]; then
  echo "[build-kernel] building tools/aurora-bindgen..."
  rm -rf tools/aurora-bindgen/build
  python3 tools/aurora-bindgen/build.py
fi

ASAHI_CFG="$KERNEL_DIR/recipe-asahi.config"
if [ -f "$LINUX_SRC/arch/arm64/configs/asahi.config" ]; then
  ASAHI_CFG="$LINUX_SRC/arch/arm64/configs/asahi.config"
fi
echo "[build-kernel] using asahi base config: $ASAHI_CFG"

rm -rf "$KBUILD" && mkdir -p "$KBUILD"
make O="$KBUILD" LLVM=1 HOSTCC=cc HOSTCXX=c++ ARCH=arm64 defconfig
ARCH=arm64 KCONFIG_CONFIG="$KBUILD/.config" bash scripts/kconfig/merge_config.sh -O "$KBUILD" -m "$KBUILD/.config" \
  "$ASAHI_CFG" \
  "$KERNEL_DIR/recipe-loop.config" \
  "$KERNEL_DIR/recipe-aurora-j616c.config" \
  "$KERNEL_DIR/recipe-nixos.config" \
  "$KERNEL_DIR/recipe-aurora-j616c-aop-audio.config"
make O="$KBUILD" LLVM=1 HOSTCC=cc HOSTCXX=c++ ARCH=arm64 olddefconfig

echo "[build-kernel] verifying critical kernel configs..."
for req in \
  CONFIG_ARM64_CTXR_EXECMEM=y \
  CONFIG_BRCMFMAC=m \
  CONFIG_BT_HCIBCM4377=m \
  CONFIG_BT_RFCOMM=y \
  CONFIG_BT_RFCOMM_TTY=y \
  CONFIG_UHID=m \
  CONFIG_EXFAT_FS=m \
  CONFIG_APPLE_CLPC=y \
  CONFIG_DRM_APPLE=y \
  CONFIG_DRM_APPLE_AUDIO=y \
  CONFIG_TYPEC_DP_ALTMODE=y \
  CONFIG_DRM_AUX_HPD_BRIDGE=y \
  CONFIG_MUX_APPLE_DPXBAR=y \
  CONFIG_DRM_ASAHI=y \
  CONFIG_DRM_ASAHI_G16=y \
  CONFIG_ZRAM=m \
  CONFIG_ZRAM_BACKEND_ZSTD=y; do
  grep -qx "$req" "$KBUILD/.config" || { echo "ERROR: missing required config $req" >&2; exit 1; }
done
# olddefconfig can silently discard an audio driver when a dependency changes.
while IFS= read -r req; do
  [[ "$req" == CONFIG_* ]] || continue
  grep -Fqx "$req" "$KBUILD/.config" || { echo "ERROR: missing audio config $req" >&2; exit 1; }
done < "$KERNEL_DIR/recipe-aurora-j616c-aop-audio.config"
echo "[build-kernel] critical and audio configs verified."

make O="$KBUILD" LLVM=1 HOSTCC=cc HOSTCXX=c++ ARCH=arm64 LOCALVERSION= -j"$JOBS" Image.gz dtbs modules

echo "[build-kernel] verifying T6041 DCP/GFX support in Image.gz..."
python3 -c "import gzip, pathlib, sys; raw = gzip.decompress(pathlib.Path(sys.argv[1]).read_bytes()); assert b\"71F140DC-F18D-31B3-9772-537A5CC8400D\" in raw or (b\"apple,t6041-dcp\" in raw and b\"mBoot-20457.41.3\" in raw), \"Image.gz missing T6041 DCP/GFX support!\"; print(\"[build-kernel] T6041 DCP/GFX support verified in Image.gz.\")" "$KBUILD/arch/arm64/boot/Image.gz"

rm -rf "$KMODS"
make O="$KBUILD" LLVM=1 HOSTCC=cc HOSTCXX=c++ ARCH=arm64 LOCALVERSION= INSTALL_MOD_PATH="$KMODS" INSTALL_MOD_STRIP=1 modules_install

rm -rf "$OUT_DIR" && mkdir -p "$OUT_DIR"
cp "$KBUILD/arch/arm64/boot/Image.gz" "$OUT_DIR/Image.gz"
cp "$KBUILD/arch/arm64/boot/dts/apple/t6041-j616c.dtb" "$OUT_DIR/t6041-j616c.dtb"
cp "$KBUILD/.config" "$OUT_DIR/kernel.config"
cp "$KBUILD/include/config/kernel.release" "$OUT_DIR/kernel.release"
tar -C "$KMODS" -cf "$OUT_DIR/modules.tar" lib/modules
rm -rf "$KBUILD" "$KMODS"
' -- "$LINUX_SRC" "$KERNEL_DIR" "$KBUILD" "$KMODS" "$OUT_DIR" "$JOBS"

T1="$(date +%s)"
echo "[build-kernel] DONE: $(cat "$OUT_DIR/kernel.release") in $((T1 - T0))s -> $OUT_DIR"
