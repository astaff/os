#!/usr/bin/env bash
set -euo pipefail

# Builds `Install OS.app` and packages it into a signed macOS `.dmg`
# (`NixOS-MacBook-standard.dmg` by default, or `NixOS-MacBook-full.dmg` with `--full`).
#
# Runs natively on macOS (`hdiutil` + `codesign`).
# Bundle integrity uses CNSA 2.0 pure cryptography: SHA-512 (`SHA512SUMS`)
# signed directly with FIPS 204 ML-DSA-87 (`SHA512SUMS.sig`).
#
# Environment variables:
#   CODESIGN_IDENTITY  - signing identity for `codesign` (default: `-` for ad-hoc)
#   SIGNING_KEY        - path to ML-DSA-87 release signing key (`release-mldsa87.key`)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUNDLE_DIR=""
OUT_DIR="$ROOT_DIR/dist"
EDITION="standard"
WEIGHTS_DIR=""
SIGNING_KEY="${SIGNING_KEY:-}"
CODESIGN_IDENTITY="${CODESIGN_IDENTITY:--}"
EXPORT_APP_TEMPLATE=""
ALLOW_UNSIGNED_DEV=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --bundle-dir)
            BUNDLE_DIR="$2"; shift 2 ;;
        --out-dir)
            OUT_DIR="$2"; shift 2 ;;
        --standard)
            EDITION="standard"; shift ;;
        --lite)
            EDITION="lite"; shift ;;
        --full)
            EDITION="full"; shift ;;
        --weights-dir)
            WEIGHTS_DIR="$2"; shift 2 ;;
        --signing-key)
            SIGNING_KEY="$2"; shift 2 ;;
        --codesign-identity)
            CODESIGN_IDENTITY="$2"; shift 2 ;;
        --export-app-template)
            EXPORT_APP_TEMPLATE="$2"; shift 2 ;;
        --allow-unsigned-dev)
            ALLOW_UNSIGNED_DEV=1; shift ;;
        *)
            echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [[ -z "$BUNDLE_DIR" ]]; then
    echo "Usage: $0 --bundle-dir <path/to/os-bundle> [--out-dir <dir>] [--standard|--full|--lite] [--signing-key <release-mldsa87.key>] [--export-app-template <path.zip>]" >&2
    exit 2
fi

echo "=== Building Release Binaries (os-install, os-recovery, os-gui) ==="
cargo build --release --manifest-path "$ROOT_DIR/Cargo.toml" --workspace
"$ROOT_DIR/scripts/make-app-bundle.sh" "$OUT_DIR"

STAGE_DIR="$OUT_DIR/dmg-stage-$EDITION"
APP_BUNDLE="$STAGE_DIR/Install OS.app"
BUNDLE_STAGE="$STAGE_DIR/.bundle"
DMG_NAME="NixOS-MacBook-${EDITION}.dmg"
DMG_PATH="$OUT_DIR/$DMG_NAME"

rm -rf "$STAGE_DIR" "$DMG_PATH"
mkdir -p \
    "$APP_BUNDLE/Contents/MacOS" \
    "$APP_BUNDLE/Contents/Resources" \
    "$BUNDLE_STAGE"

cp "$ROOT_DIR/target/release/os-gui" "$APP_BUNDLE/Contents/MacOS/os-gui"
chmod +x "$APP_BUNDLE/Contents/MacOS/os-gui"

cp "$ROOT_DIR/target/release/os-install" "$APP_BUNDLE/Contents/MacOS/os-install"
chmod +x "$APP_BUNDLE/Contents/MacOS/os-install"

cp -R "$OUT_DIR/Finish OS Install.app" "$APP_BUNDLE/Contents/Resources/Finish OS Install.app"

if [[ -f "$ROOT_DIR/assets/nixos.icns" ]]; then
    cp "$ROOT_DIR/assets/nixos.icns" "$APP_BUNDLE/Contents/Resources/nixos.icns"
fi
if [[ -f "$ROOT_DIR/assets/nixos-icon.png" ]]; then
    cp "$ROOT_DIR/assets/nixos-icon.png" "$APP_BUNDLE/Contents/Resources/nixos-icon.png"
fi

# Stage verified OS bundle artifacts in hidden sibling `.bundle/` on the DMG root
# so `Install OS.app` stays ~6 MiB and macOS Gatekeeper verifies it in milliseconds.
for f in m1n1.macho boot.bin os-rootfs.img.zst os-rootfs.json; do
    cp -L "$BUNDLE_DIR/$f" "$BUNDLE_STAGE/$f"
done

# Copy pre-signed SHA512SUMS + SHA512SUMS.sig if present and SIGNING_KEY is unset;
# otherwise regenerate SHA512SUMS over staged bundle artifacts and sign with ML-DSA-87.
if [[ -z "$SIGNING_KEY" && -f "$BUNDLE_DIR/SHA512SUMS" && -f "$BUNDLE_DIR/SHA512SUMS.sig" ]]; then
    cp "$BUNDLE_DIR/SHA512SUMS" "$BUNDLE_STAGE/SHA512SUMS"
    cp "$BUNDLE_DIR/SHA512SUMS.sig" "$BUNDLE_STAGE/SHA512SUMS.sig"
    if [[ -f "$BUNDLE_DIR/SHA512SUMS.pub" ]]; then
        cp "$BUNDLE_DIR/SHA512SUMS.pub" "$BUNDLE_STAGE/SHA512SUMS.pub"
    fi
else
    (
        cd "$BUNDLE_STAGE"
        shasum -a 512 m1n1.macho boot.bin os-rootfs.img.zst os-rootfs.json > SHA512SUMS
    )
    if [[ -n "$SIGNING_KEY" ]]; then
        "$ROOT_DIR/target/release/os-install" \
            --sign-manifest "$BUNDLE_STAGE/SHA512SUMS" \
            --signing-key "$SIGNING_KEY"
    elif [[ "$ALLOW_UNSIGNED_DEV" != "1" ]]; then
        echo "error: missing ML-DSA-87 signing key (--signing-key or SIGNING_KEY) and no pre-signed SHA512SUMS.sig in $BUNDLE_DIR" >&2
        exit 1
    fi
fi

# Verify staged manifest right now (fail-closed against embedded ML-DSA-87 release pubkey!)
if [[ -f "$BUNDLE_STAGE/SHA512SUMS.sig" ]]; then
    "$ROOT_DIR/target/release/os-install" \
        --verify-manifest "$BUNDLE_STAGE"
else
    "$ROOT_DIR/target/release/os-install" \
        --verify-manifest "$BUNDLE_STAGE" \
        --allow-unsigned-dev
fi

if [[ -n "$WEIGHTS_DIR" ]]; then
    mkdir -p "$APP_BUNDLE/Contents/Resources/weights"
    cp -R "$WEIGHTS_DIR/." "$APP_BUNDLE/Contents/Resources/weights/"
fi

cat > "$APP_BUNDLE/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleExecutable</key>
    <string>os-gui</string>
    <key>CFBundleIconFile</key>
    <string>nixos</string>
    <key>CFBundleIdentifier</key>
    <string>org.nixos.apple-silicon.os-installer</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Install OS</string>
    <key>CFBundleDisplayName</key>
    <string>Install OS</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.4.0</string>
    <key>CFBundleVersion</key>
    <string>4</string>
    <key>LSMinimumSystemVersion</key>
    <string>27.2</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

MIN_FREE_GIB="40"
if [[ "$EDITION" == "full" ]]; then
    MIN_FREE_GIB="70"
fi

# Early-adopter README.txt in the DMG root next to Install OS.app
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

echo "=== Signing Bundles (identity: $CODESIGN_IDENTITY) ==="
codesign --force --deep --sign "$CODESIGN_IDENTITY" "$APP_BUNDLE/Contents/Resources/Finish OS Install.app"
codesign --force --deep --sign "$CODESIGN_IDENTITY" "$APP_BUNDLE"
codesign --verify --deep --strict --verbose=2 "$APP_BUNDLE"

if [[ -n "$EXPORT_APP_TEMPLATE" ]]; then
    echo "=== Exporting Reusable Signed App Template -> $EXPORT_APP_TEMPLATE ==="
    mkdir -p "$(dirname "$EXPORT_APP_TEMPLATE")"
    rm -f "$EXPORT_APP_TEMPLATE"
    ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$EXPORT_APP_TEMPLATE"
    ls -lh "$EXPORT_APP_TEMPLATE"
fi

# os-rootfs.img.zst is already zstd-compressed; use UDRO for all editions
# to avoid wasting minutes running zlib over incompressible zstd payloads.
DMG_FORMAT="UDRO"

echo "=== Packaging $DMG_PATH (format: $DMG_FORMAT) ==="
hdiutil create \
    -volname "NixOS on MacBook" \
    -srcfolder "$STAGE_DIR" \
    -ov \
    -format "$DMG_FORMAT" \
    "$DMG_PATH"

echo "=== Verifying $DMG_PATH ==="
hdiutil verify "$DMG_PATH"
ls -lh "$DMG_PATH"
