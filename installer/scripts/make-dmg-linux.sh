#!/usr/bin/env bash
set -euo pipefail
umask 022

# Packages a J616c macOS `.dmg` installer natively on NixOS / Linux by combining:
#   1. A macOS-built, pre-signed `Install OS.app` template archive
#      (`Install-OS-app-template.zip`, created once on macOS via
#      `make-dmg.sh --export-app-template`).
#   2. A freshly built Linux OS bundle (`m1n1.macho`, `boot.bin`, `os-rootfs.img.zst`,
#      `os-rootfs.json`) signed natively on Linux with CNSA 2.0 SHA-512 + ML-DSA-87.
#
# Because `.bundle/` sits outside `Install OS.app` on the DMG root, future NixOS
# releases (v5, v6, ...) can be packaged into ready-to-mount macOS `.dmg` installers
# completely from NixOS without booting macOS (unless the Rust macOS UI itself changes).
#
# NixOS dependencies (run inside nix shell if not installed):
#   nix shell nixpkgs#hfsprogs nixpkgs#unzip nixpkgs#cargo nixpkgs#rustc
#
# Usage:
#   ./installer/scripts/make-dmg-linux.sh \
#     --bundle-dir /path/to/os-bundle-v5-standard \
#     --app-template /path/to/Install-OS-app-template.zip \
#     --signing-key ~/.config/os-release/release-mldsa87.key \
#     [--full | --standard] [--out-dir ./dist]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUNDLE_DIR=""
APP_TEMPLATE=""
OUT_DIR="$ROOT_DIR/dist"
EDITION="standard"
SIGNING_KEY="${SIGNING_KEY:-}"
OS_INSTALL_BIN=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --bundle-dir)
            BUNDLE_DIR="$2"; shift 2 ;;
        --app-template)
            APP_TEMPLATE="$2"; shift 2 ;;
        --out-dir)
            OUT_DIR="$2"; shift 2 ;;
        --standard)
            EDITION="standard"; shift ;;
        --full)
            EDITION="full"; shift ;;
        --signing-key)
            SIGNING_KEY="$2"; shift 2 ;;
        --os-install-bin)
            OS_INSTALL_BIN="$2"; shift 2 ;;
        *)
            echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [[ -z "$BUNDLE_DIR" || -z "$APP_TEMPLATE" || -z "$SIGNING_KEY" ]]; then
    echo "Usage: $0 --bundle-dir <dir> --app-template <Install-OS-app-template.zip> --signing-key <release-mldsa87.key> [--standard|--full] [--out-dir <dir>]" >&2
    exit 2
fi

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "error: make-dmg-linux.sh is for Linux/NixOS; use make-dmg.sh on macOS" >&2
    exit 1
fi

command -v mkfs.hfsplus >/dev/null 2>&1 || { echo "error: mkfs.hfsplus not found (use: nix shell nixpkgs#hfsprogs)" >&2; exit 1; }
FSCK_HFSPLUS=$(type -P fsck.hfsplus) || { echo "error: fsck.hfsplus not found" >&2; exit 1; }
command -v sha512sum >/dev/null 2>&1 || { echo "error: sha512sum not found" >&2; exit 1; }
command -v unzip >/dev/null 2>&1 || { echo "error: unzip not found (use: nix shell nixpkgs#unzip)" >&2; exit 1; }

if [[ -z "$OS_INSTALL_BIN" ]]; then
    echo "=== Building native Linux os-install (for ML-DSA-87 signing & verification) ==="
    cargo build --locked --release --manifest-path "$ROOT_DIR/Cargo.toml" -p os-install
    OS_INSTALL_BIN="$ROOT_DIR/target/release/os-install"
fi

mkdir -p "$OUT_DIR"
PRIV=()
if (( EUID != 0 )); then PRIV=(sudo); fi
DMG_NAME="J616c-OS-${EDITION}.dmg"
DMG_PATH="$OUT_DIR/$DMG_NAME"
[[ ! -e "$DMG_PATH" && ! -L "$DMG_PATH" ]] || { echo "refusing to replace $DMG_PATH" >&2; exit 1; }
WORK_DIR="$(mktemp -d)"
MNT_DIR="$WORK_DIR/mnt"
STAGE_DIR="$WORK_DIR/stage"
BUNDLE_STAGE="$STAGE_DIR/.bundle"
PARTIAL=""
CHECK_DEV=""

cleanup() {
    set +e
    if mountpoint -q "$MNT_DIR" 2>/dev/null; then
        "${PRIV[@]}" umount "$MNT_DIR" || { echo "Still mounted at $MNT_DIR" >&2; return 1; }
    fi
    if [[ -n "$CHECK_DEV" ]]; then
        "${PRIV[@]}" losetup -d "$CHECK_DEV" || { echo "Still attached at $CHECK_DEV" >&2; return 1; }
    fi
    if [[ -n "$PARTIAL" ]]; then rm -f "$PARTIAL"; fi
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR" "$BUNDLE_STAGE" "$MNT_DIR"

echo "=== Unpacking pre-signed Install OS.app template ==="
unzip -q "$APP_TEMPLATE" -d "$STAGE_DIR"
if [[ ! -d "$STAGE_DIR/Install OS.app" ]]; then
    echo "error: template archive did not contain top-level 'Install OS.app'" >&2
    exit 1
fi
rm -rf "$STAGE_DIR/__MACOSX"
for binary in MacOS/os-gui MacOS/os-install "Resources/Finish OS Install.app/Contents/MacOS/os-recovery"; do
    [[ -x "$STAGE_DIR/Install OS.app/Contents/$binary" ]] || { echo "Missing executable $binary" >&2; exit 1; }
done

echo "=== Staging & signing bundle with CNSA 2.0 SHA-512 + ML-DSA-87 ==="
for f in m1n1.macho boot.bin os-rootfs.img.zst os-rootfs.json; do
    cp -L "$BUNDLE_DIR/$f" "$BUNDLE_STAGE/$f"
done

MIN_FREE_GIB=$(python3 -I -B "$ROOT_DIR/scripts/check-image.py" "$BUNDLE_STAGE" "$EDITION")
python3 -I -B "$ROOT_DIR/../system/build-boot-bin.py" --installer --verify "$BUNDLE_STAGE/boot.bin"
(
    cd "$BUNDLE_STAGE"
    sha512sum m1n1.macho boot.bin os-rootfs.img.zst os-rootfs.json > SHA512SUMS
)
"$OS_INSTALL_BIN" --sign-manifest "$BUNDLE_STAGE/SHA512SUMS" --signing-key "$SIGNING_KEY"
"$OS_INSTALL_BIN" --verify-manifest "$BUNDLE_STAGE"

cat > "$STAGE_DIR/README.txt" <<EOF
J616c NixOS Installer ($EDITION edition) — Apple M4 Max (macOS 27.2.1 stub)
===========================================================================

1. Clearing macOS Gatekeeper (ad-hoc signed build):
   Run once in Terminal:
       xattr -d com.apple.quarantine $DMG_NAME && open $DMG_NAME
   (Or: open $DMG_NAME, try opening "Install OS.app", then go to
    System Settings -> Privacy & Security -> Open Anyway.)

2. Install in 3 steps:
   Step 1: Ensure >= ${MIN_FREE_GIB} GiB of free space exists after APFS on disk0
           (Disk Utility -> Partition -> shrink Macintosh HD; never erase it).
   Step 2: Open "Install OS.app" and click "Install NixOS". It automatically
           creates a fresh minimal NixOS (macOS 27.2.1) stub volume, verifies
           the ML-DSA-87 / SHA-512 signed bundle, stages device-local Wi-Fi,
           Bluetooth, trackpad, and camera firmware, streams NixOS, and sets
           up 1TR recovery.
   Step 3: Shut down, hold the Power button until "Loading startup options"
           appears, select NixOS (snowflake), and click Enroll & Reboot in
           "Finish OS Install.app".
EOF

# Size HFS+ image cleanly: payload bytes + 2% + 64 MiB metadata headroom (no 4 GiB limit)
PAYLOAD_BYTES="$(du -sb "$STAGE_DIR" | awk '{print $1}')"
IMG_MIB=$(( (PAYLOAD_BYTES + PAYLOAD_BYTES / 50 + 67108864 + 1048575) / 1048576 ))

echo "=== Creating HFS+ macOS disk image ($IMG_MIB MiB) -> $DMG_PATH ==="
PARTIAL="$(mktemp "$OUT_DIR/.$DMG_NAME.XXXXXX")"
truncate -s "${IMG_MIB}M" "$PARTIAL"
mkfs.hfsplus -v "NixOS on MacBook Pro M4" "$PARTIAL" >/dev/null

# mount owns the writable loop device and detaches it on umount.
"${PRIV[@]}" mount -t hfsplus -o loop,rw,nosuid,nodev,noexec "$PARTIAL" "$MNT_DIR"
"${PRIV[@]}" cp -R --preserve=mode,timestamps "$STAGE_DIR/." "$MNT_DIR/"
"${PRIV[@]}" umount "$MNT_DIR"
# Linux fsck.hfsplus needs block-device ioctls. Keep the same read-only
# mapping for the unmounted check and the subsequent mounted readback.
CHECK_DEV=$("${PRIV[@]}" losetup --find --show --read-only "$PARTIAL")
"${PRIV[@]}" "$FSCK_HFSPLUS" -n "$CHECK_DEV"
"${PRIV[@]}" mount -t hfsplus -o ro,nosuid,nodev,noexec "$CHECK_DEV" "$MNT_DIR"
"$OS_INSTALL_BIN" --verify-manifest "$MNT_DIR/.bundle"
diff -qr "$STAGE_DIR/Install OS.app" "$MNT_DIR/Install OS.app"
"${PRIV[@]}" umount "$MNT_DIR"
"${PRIV[@]}" losetup -d "$CHECK_DEV"
CHECK_DEV=""
mv -T --no-clobber "$PARTIAL" "$DMG_PATH"
[[ ! -e "$PARTIAL" ]] || { echo "output already exists: $DMG_PATH" >&2; exit 1; }
PARTIAL=""
echo "=== Built HFS+ image with verified bundle ==="
ls -lh "$DMG_PATH"
sha512sum "$DMG_PATH"
