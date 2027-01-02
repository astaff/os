#!/usr/bin/env bash
set -euo pipefail

# Builds `Finish OS Install.app` for macOS 1TR Recovery from the `os-recovery` Rust binary.
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${1:-$ROOT_DIR/dist}"
APP_BUNDLE="$OUT_DIR/Finish OS Install.app"

echo "Building os-recovery (release)..."
cargo build --release --manifest-path "$ROOT_DIR/Cargo.toml" -p os-recovery

BIN="$ROOT_DIR/target/release/os-recovery"
if [[ ! -x "$BIN" ]]; then
    echo "error: expected release binary at $BIN" >&2
    exit 1
fi

rm -rf "$APP_BUNDLE"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources/en.lproj"

cp "$BIN" "$APP_BUNDLE/Contents/MacOS/os-recovery"
chmod +x "$APP_BUNDLE/Contents/MacOS/os-recovery"

# Recovery Springboard requires localized CFBundleDisplayName in en.lproj/InfoPlist.strings
cat > "$APP_BUNDLE/Contents/Resources/en.lproj/InfoPlist.strings" <<'EOF'
"CFBundleDisplayName" = "Finish OS Install";
EOF

# Build NixOS snowflake .icns from assets/nixos-icon.png if on macOS
if [[ -f "$ROOT_DIR/assets/nixos-icon.png" ]] && command -v iconutil >/dev/null 2>&1; then
    ICONSET="$(mktemp -d)/nixos.iconset"
    mkdir -p "$ICONSET"
    for sz in 16 32 128 256 512; do
        sips -z "$sz" "$sz" "$ROOT_DIR/assets/nixos-icon.png" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
        sz2=$((sz * 2))
        sips -z "$sz2" "$sz2" "$ROOT_DIR/assets/nixos-icon.png" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
    done
    iconutil -c icns "$ICONSET" -o "$ROOT_DIR/assets/nixos.icns"
    rm -rf "$(dirname "$ICONSET")"
fi

if [[ -f "$ROOT_DIR/assets/nixos.icns" ]]; then
    cp "$ROOT_DIR/assets/nixos.icns" "$APP_BUNDLE/Contents/Resources/nixos.icns"
fi

cat > "$APP_BUNDLE/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleExecutable</key>
    <string>os-recovery</string>
    <key>CFBundleIconFile</key>
    <string>nixos</string>
    <key>CFBundleIdentifier</key>
    <string>org.nixos.apple-silicon.os-recovery</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Finish OS Install</string>
    <key>CFBundleDisplayName</key>
    <string>Finish OS Install</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>27.2</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

echo "Built bundle: $APP_BUNDLE"
