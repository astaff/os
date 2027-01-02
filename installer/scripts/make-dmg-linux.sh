#!/usr/bin/env bash
set -euo pipefail
umask 022

# Packages a NixOS MacBook (M1–M4) `.dmg` installer natively on NixOS / Linux by combining:
#   1. A freshly cross-compiled & ad-hoc signed universal `Install OS.app`
#      (built automatically via `build-macos-app-linux.sh`, or unpacked from
#      `--app-template <Install-OS-app-universal.zip>`).
#   2. A freshly built Linux OS bundle (`m1n1.macho`, `boot.bin`, `os-rootfs.img.zst`,
#      `os-rootfs.json`) signed natively on Linux with CNSA 2.0 SHA-512 + ML-DSA-87.
#
# Usage:
#   ./installer/scripts/make-dmg-linux.sh \
#     --bundle-dir /path/to/os-bundle-v5-full \
#     [--app-template /path/to/Install-OS-app-universal.zip] \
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

if [[ -z "$BUNDLE_DIR" || -z "$SIGNING_KEY" ]]; then
    echo "Usage: $0 --bundle-dir <dir> [--app-template <Install-OS-app-universal.zip>] --signing-key <release-mldsa87.key> [--standard|--full] [--out-dir <dir>]" >&2
    exit 2
fi

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "error: make-dmg-linux.sh is for Linux/NixOS; use make-dmg.sh on macOS" >&2
    exit 1
fi

FLAKE_DIR="$(cd "$ROOT_DIR/../system" && pwd)"
if ! command -v mkfs.hfsplus >/dev/null 2>&1; then
    HFSPROGS_DIR="$(nix build --no-link --print-out-paths --impure --expr 'let fl = builtins.getFlake "path:'"$FLAKE_DIR"'"; pkgs = import fl.inputs.nixpkgs { system = "aarch64-linux"; }; in pkgs.hfsprogs')"
    export PATH="$HFSPROGS_DIR/bin:$PATH"
fi
command -v mkfs.hfsplus >/dev/null 2>&1 || { echo "error: mkfs.hfsplus not found" >&2; exit 1; }
FSCK_HFSPLUS=$(type -P fsck.hfsplus) || { echo "error: fsck.hfsplus not found" >&2; exit 1; }
command -v sha512sum >/dev/null 2>&1 || { echo "error: sha512sum not found" >&2; exit 1; }
if [[ -n "$APP_TEMPLATE" ]]; then
    command -v unzip >/dev/null 2>&1 || { echo "error: unzip not found (use: nix shell nixpkgs#unzip)" >&2; exit 1; }
fi

if [[ -z "$OS_INSTALL_BIN" ]]; then
    echo "=== Building native Linux os-install (for ML-DSA-87 signing & verification) ==="
    cargo build --locked --release --manifest-path "$ROOT_DIR/Cargo.toml" -p os-install
    OS_INSTALL_BIN="$ROOT_DIR/target/release/os-install"
fi

mkdir -p "$OUT_DIR"
PRIV=()
USE_KVM_HFSPLUS=0
if (( EUID != 0 )); then
    if sudo -n true 2>/dev/null; then
        PRIV=(sudo)
    elif [[ -r /dev/kvm && -w /dev/kvm ]]; then
        USE_KVM_HFSPLUS=1
    else
        PRIV=(sudo)
    fi
fi
DMG_NAME="NixOS-MacBook-${EDITION}.dmg"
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

if [[ -n "$APP_TEMPLATE" ]]; then
    echo "=== Unpacking pre-signed Install OS.app template ==="
    unzip -q "$APP_TEMPLATE" -d "$STAGE_DIR"
else
    echo "=== Cross-building fresh universal M1–M4 Install OS.app from current Rust workspace ==="
    "$ROOT_DIR/scripts/build-macos-app-linux.sh" --out-dir "$STAGE_DIR"
fi
if [[ ! -d "$STAGE_DIR/Install OS.app" ]]; then
    echo "error: stage directory did not contain top-level 'Install OS.app'" >&2
    exit 1
fi
rm -rf "$STAGE_DIR/__MACOSX"
if grep -q 'org\.j616c\.os-installer' "$STAGE_DIR/Install OS.app/Contents/Info.plist"; then
    echo "error: refusing stale J616c-only Install OS.app template (org.j616c.os-installer); omit --app-template to cross-build current multi-device installer" >&2
    exit 1
fi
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
NixOS MacBook Installer ($EDITION edition) — Apple Silicon M1–M4 (Requires macOS 27.2+)
======================================================================================

0. Host macOS Requirement:
   macOS 27.2 or newer must be installed on Macintosh HD before running this installer.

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
mkfs.hfsplus -v "NixOS on MacBook" "$PARTIAL" >/dev/null

if [[ "$USE_KVM_HFSPLUS" == "1" ]]; then
    echo "=== Populating & fsck-verifying HFS+ image via unprivileged KVM Linux hfsplus.ko ==="
    "$ROOT_DIR/scripts/kvm-hfsplus.sh" populate \
        --dmg "$PARTIAL" \
        --stage-dir "$STAGE_DIR" \
        --os-install-bin "$OS_INSTALL_BIN"
else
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
fi
chmod 0644 "$PARTIAL"
mv -T --no-clobber "$PARTIAL" "$DMG_PATH"
[[ ! -e "$PARTIAL" ]] || { echo "output already exists: $DMG_PATH" >&2; exit 1; }
PARTIAL=""
echo "=== Built HFS+ image with verified bundle ==="
ls -lh "$DMG_PATH"
sha512sum "$DMG_PATH"
