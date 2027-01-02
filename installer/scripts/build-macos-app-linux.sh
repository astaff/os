#!/usr/bin/env bash
set -euo pipefail
umask 022

# Cross-compiles and ad-hoc signs the universal M1–M4 macOS installer bundle
# (`Install OS.app` + nested 1TR `Finish OS Install.app`) natively on aarch64-linux
# against the macOS 26.5 SDK pinned in `system/flake.lock` (`LSMinimumSystemVersion=27.2`).
#
# Usage:
#   ./installer/scripts/build-macos-app-linux.sh \
#     --out-dir /path/to/stage \
#     [--export-zip /path/to/Install-OS-app-universal.zip]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FLAKE_DIR="$(cd "$ROOT_DIR/../system" && pwd)"
OUT_DIR=""
EXPORT_ZIP=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --out-dir)
            OUT_DIR="$2"; shift 2 ;;
        --export-zip)
            EXPORT_ZIP="$2"; shift 2 ;;
        *)
            echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [[ -z "$OUT_DIR" ]]; then
    echo "Usage: $0 --out-dir <dir> [--export-zip <Install-OS-app-universal.zip>]" >&2
    exit 2
fi

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "error: build-macos-app-linux.sh is for Linux hosts; use make-dmg.sh on macOS" >&2
    exit 1
fi

echo "=== Resolving pinned macOS 26 SDK & Darwin cross-toolchain from system/flake.lock ==="
TOOLS_DIR="$(nix build --no-link --print-out-paths --impure --expr 'let fl = builtins.getFlake "path:'"$FLAKE_DIR"'"; pkgs = import fl.inputs.nixpkgs { system = "aarch64-linux"; }; in pkgs.symlinkJoin { name = "darwin-cross-tools"; paths = [ pkgs.llvmPackages.clang-unwrapped pkgs.lld pkgs.llvmPackages.bintools-unwrapped pkgs.rcodesign pkgs.zip ]; }')"
SDK_ROOT="$(nix build --no-link --print-out-paths --impure --expr 'let fl = builtins.getFlake "path:'"$FLAKE_DIR"'"; pkgs = import fl.inputs.nixpkgs { system = "aarch64-linux"; }; in pkgs."apple-sdk_26".src')"

if [[ ! -f "$SDK_ROOT/SDKSettings.json" ]]; then
    SDK_SETTINGS="$(find "$SDK_ROOT" -maxdepth 3 -name SDKSettings.json -print -quit)"
    if [[ -z "$SDK_SETTINGS" ]]; then
        echo "error: SDKSettings.json not found under $SDK_ROOT" >&2
        exit 1
    fi
    SDK_ROOT="$(dirname "$SDK_SETTINGS")"
fi

CLANG_BIN="$TOOLS_DIR/bin/clang"
OTOOL_BIN="$TOOLS_DIR/bin/llvm-otool"
RCODESIGN_BIN="$TOOLS_DIR/bin/rcodesign"
ZIP_BIN="$TOOLS_DIR/bin/zip"

mkdir -p "$ROOT_DIR/target"
WRAPPER="$ROOT_DIR/target/aarch64-apple-darwin-clang-wrapper.sh"
cat > "$WRAPPER" <<EOF
#!/usr/bin/env bash
export PATH="$TOOLS_DIR/bin:\$PATH"
exec "$CLANG_BIN" --target=arm64-apple-macos26.5 -isysroot "$SDK_ROOT" -fuse-ld=lld "\$@"
EOF
chmod 755 "$WRAPPER"

echo "=== Cross-compiling os-gui, os-install, and os-recovery (aarch64-apple-darwin, host macOS >= 27.2) ==="
(
    export PATH="$TOOLS_DIR/bin:$PATH"
    export MACOSX_DEPLOYMENT_TARGET="26.5"
    export SDKROOT="$SDK_ROOT"
    export CC_aarch64_apple_darwin="$WRAPPER"
    export CARGO_TARGET_AARCH64_APPLE_DARWIN_LINKER="$WRAPPER"
    cargo build --locked --release --manifest-path "$ROOT_DIR/Cargo.toml" --workspace --target aarch64-apple-darwin
)

DARWIN_REL="$ROOT_DIR/target/aarch64-apple-darwin/release"
for bin in os-gui os-install os-recovery; do
    [[ -x "$DARWIN_REL/$bin" ]] || { echo "error: missing Darwin binary $DARWIN_REL/$bin" >&2; exit 1; }
done

mkdir -p "$OUT_DIR"
APP_BUNDLE="$OUT_DIR/Install OS.app"
RECOVERY_BUNDLE="$APP_BUNDLE/Contents/Resources/Finish OS Install.app"
rm -rf "$APP_BUNDLE"

mkdir -p \
    "$APP_BUNDLE/Contents/MacOS" \
    "$APP_BUNDLE/Contents/Resources" \
    "$RECOVERY_BUNDLE/Contents/MacOS" \
    "$RECOVERY_BUNDLE/Contents/Resources/en.lproj"

install -m 755 "$DARWIN_REL/os-gui" "$APP_BUNDLE/Contents/MacOS/os-gui"
install -m 755 "$DARWIN_REL/os-install" "$APP_BUNDLE/Contents/MacOS/os-install"
install -m 755 "$DARWIN_REL/os-recovery" "$RECOVERY_BUNDLE/Contents/MacOS/os-recovery"

install -m 644 "$ROOT_DIR/assets/nixos.icns" "$APP_BUNDLE/Contents/Resources/nixos.icns"
install -m 644 "$ROOT_DIR/assets/nixos-icon.png" "$APP_BUNDLE/Contents/Resources/nixos-icon.png"
install -m 644 "$ROOT_DIR/assets/nixos.icns" "$RECOVERY_BUNDLE/Contents/Resources/nixos.icns"

cat > "$RECOVERY_BUNDLE/Contents/Resources/en.lproj/InfoPlist.strings" <<'EOF'
"CFBundleDisplayName" = "Finish OS Install";
EOF

cat > "$RECOVERY_BUNDLE/Contents/Info.plist" <<'EOF'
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
    <string>0.5.0</string>
    <key>CFBundleVersion</key>
    <string>5</string>
    <key>LSMinimumSystemVersion</key>
    <string>27.2</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

cat > "$APP_BUNDLE/Contents/Info.plist" <<'EOF'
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
    <string>0.5.0</string>
    <key>CFBundleVersion</key>
    <string>5</string>
    <key>LSMinimumSystemVersion</key>
    <string>27.2</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
EOF

echo "=== Ad-hoc signing nested Finish OS Install.app and outer Install OS.app ==="
"$RCODESIGN_BIN" sign "$RECOVERY_BUNDLE" >/dev/null
"$RCODESIGN_BIN" sign "$APP_BUNDLE" >/dev/null

echo "=== Verifying Mach-O headers, LC_CODE_SIGNATURE page hashes, CodeResources & 29-board catalog ==="
for mach in \
    "$APP_BUNDLE/Contents/MacOS/os-gui" \
    "$APP_BUNDLE/Contents/MacOS/os-install" \
    "$RECOVERY_BUNDLE/Contents/MacOS/os-recovery"; do
    "$OTOOL_BIN" -hv "$mach" | grep -qE 'MH_MAGIC_64[[:space:]]+ARM64.*EXECUTE.*PIE'
    "$OTOOL_BIN" -L "$mach" | grep -q '/usr/lib/libSystem.B.dylib'
done

python3 -I -B - "$APP_BUNDLE" "$ROOT_DIR/crates/os-core/src/release-mldsa87.pub" <<'VERIFY_PY'
import base64
import hashlib
import plistlib
from pathlib import Path
import struct
import sys

app = Path(sys.argv[1])
pubkey = Path(sys.argv[2]).read_bytes()
rec = app / "Contents/Resources/Finish OS Install.app"

pubkey_raw = base64.b64decode(b"".join(ln for ln in pubkey.splitlines() if not ln.startswith(b"-----")))
assert len(pubkey_raw) == 2592, f"unexpected decoded ML-DSA-87 pubkey size {len(pubkey_raw)}"

outer_info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
inner_info = plistlib.loads((rec / "Contents/Info.plist").read_bytes())
assert outer_info["CFBundleIdentifier"] == "org.nixos.apple-silicon.os-installer"
assert inner_info["CFBundleIdentifier"] == "org.nixos.apple-silicon.os-recovery"

for p in app.rglob("*"):
    if p.is_file():
        data = p.read_bytes()
        assert b"org.j616c.os-installer" not in data, f"stale J616c identifier in {p}"
        assert b"org.j616c.os-recovery" not in data, f"stale J616c identifier in {p}"


def verify_macho_adhoc_signature(
    macho_path: Path,
    expected_ident: str | None = None,
    info_plist: Path | None = None,
    code_resources: Path | None = None,
) -> bytes:
    """Cryptographically verify LC_CODE_SIGNATURE SuperBlob, CodeDirectory 4 KiB page hashes, and special slots."""
    raw = macho_path.read_bytes()
    magic, cputype, _cpusub, filetype, ncmds, _sizeofcmds, _flags, _res = struct.unpack_from("<8I", raw, 0)
    assert magic == 0xFEEDFACF and cputype == 0x0100000C and filetype == 2, f"invalid ARM64 MH_EXECUTE header: {macho_path}"

    sig_off = sig_size = None
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<2I", raw, off)
        if cmd == 0x1D:  # LC_CODE_SIGNATURE
            sig_off, sig_size = struct.unpack_from("<2I", raw, off + 8)
            break
        off += cmdsize
    assert sig_off is not None and sig_size and sig_off + sig_size <= len(raw), f"missing LC_CODE_SIGNATURE in {macho_path}"

    sb = raw[sig_off : sig_off + sig_size]
    sb_magic, sb_len, sb_count = struct.unpack_from(">3I", sb, 0)
    assert sb_magic == 0xFADE0CC0 and sb_len <= len(sb), f"invalid CS_SuperBlob in {macho_path}"

    blobs: dict[int, bytes] = {}
    for i in range(sb_count):
        slot_type, blob_off = struct.unpack_from(">2I", sb, 12 + i * 8)
        b_magic, b_len = struct.unpack_from(">2I", sb, blob_off)
        blobs[slot_type] = sb[blob_off : blob_off + b_len]

    assert 0 in blobs, f"missing CodeDirectory slot (0) in {macho_path}"
    cd = blobs[0]
    (
        cd_magic,
        cd_len,
        cd_ver,
        cd_flags,
        hash_off,
        ident_off,
        n_special,
        n_code,
        code_limit,
        hash_size,
        hash_type,
        _platform,
        page_size_log2,
        _spare2,
    ) = struct.unpack_from(">9I4BI", cd, 0)
    assert cd_magic == 0xFADE0C02 and cd_len == len(cd), f"corrupt CodeDirectory in {macho_path}"
    assert cd_ver >= 0x20400, f"unexpected CodeDirectory version 0x{cd_ver:x}"
    assert (cd_flags & 0x2) != 0, f"expected ADHOC flag (0x2) in {macho_path}, got 0x{cd_flags:x}"
    assert hash_type == 2 and hash_size == 32, f"expected SHA-256 CodeDirectory in {macho_path}"
    assert code_limit == sig_off, f"codeLimit ({code_limit}) != LC_CODE_SIGNATURE offset ({sig_off}) in {macho_path}"

    ident_end = cd.index(b"\x00", ident_off)
    ident = cd[ident_off:ident_end].decode("utf-8")
    if expected_ident is not None:
        assert ident == expected_ident, f"expected CodeDirectory ident {expected_ident!r}, got {ident!r}"

    # Verify every 4 KiB executable page SHA-256 digest across [0 .. code_limit)
    page_size = 1 << page_size_log2
    expected_pages = (code_limit + page_size - 1) // page_size
    assert n_code == expected_pages, f"nCodeSlots {n_code} != {expected_pages} in {macho_path}"
    for idx in range(n_code):
        start = idx * page_size
        end = min(start + page_size, code_limit)
        page_sha = hashlib.sha256(raw[start:end]).digest()
        slot_sha = cd[hash_off + idx * hash_size : hash_off + (idx + 1) * hash_size]
        assert page_sha == slot_sha, f"page #{idx} SHA-256 mismatch in {macho_path}"

    def special_slot(slot_num: int) -> bytes:
        assert slot_num <= n_special, f"missing special slot -{slot_num} in {macho_path}"
        pos = hash_off - slot_num * hash_size
        return cd[pos : pos + hash_size]

    if info_plist is not None:
        assert special_slot(1) == hashlib.sha256(info_plist.read_bytes()).digest(), f"Info.plist slot mismatch in {macho_path}"
    if 2 in blobs:
        assert special_slot(2) == hashlib.sha256(blobs[2]).digest(), f"RequirementSet slot mismatch in {macho_path}"
    if code_resources is not None:
        assert special_slot(3) == hashlib.sha256(code_resources.read_bytes()).digest(), f"CodeResources slot mismatch in {macho_path}"

    return hashlib.sha256(cd).digest()[:20]  # 20-byte cdhash


def verify_bundle(bundle: Path, expected_ident: str) -> None:
    contents = bundle / "Contents"
    info_path = contents / "Info.plist"
    cr_path = contents / "_CodeSignature/CodeResources"
    assert cr_path.is_file(), f"missing {cr_path}"
    info = plistlib.loads(info_path.read_bytes())
    cr = plistlib.loads(cr_path.read_bytes())

    main_exe = contents / "MacOS" / info["CFBundleExecutable"]
    verify_macho_adhoc_signature(
        main_exe,
        expected_ident=expected_ident,
        info_plist=info_path,
        code_resources=cr_path,
    )

    for rel, entry in cr.get("files", {}).items():
        digest = entry["hash"] if isinstance(entry, dict) else entry
        target = contents / rel
        assert target.is_file(), f"CodeResources files missing target {target}"
        assert hashlib.sha1(target.read_bytes()).digest() == digest, f"SHA-1 mismatch in {cr_path} for {rel}"

    for rel, entry in cr.get("files2", {}).items():
        target = contents / rel
        assert target.is_file(), f"CodeResources files2 missing target {target}"
        if "hash2" in entry:
            assert hashlib.sha256(target.read_bytes()).digest() == entry["hash2"], f"SHA-256 mismatch in {cr_path} for {rel}"
        elif "cdhash" in entry:
            actual_cdhash = verify_macho_adhoc_signature(target)
            assert actual_cdhash == entry["cdhash"], f"cdhash mismatch for {rel}: {actual_cdhash.hex()} != {entry['cdhash'].hex()}"
        else:
            raise AssertionError(f"Unexpected files2 entry for {rel}: {entry}")


verify_bundle(rec, "org.nixos.apple-silicon.os-recovery")
verify_bundle(app, "org.nixos.apple-silicon.os-installer")
verify_macho_adhoc_signature(app / "Contents/MacOS/os-install")

expected_device_classes = [
    b"j293ap", b"j313ap", b"j314sap", b"j316sap", b"j314cap", b"j316cap",
    b"j413ap", b"j415ap", b"j493ap", b"j414sap", b"j416sap", b"j414cap", b"j416cap",
    b"j504ap", b"j613ap", b"j615ap", b"j514sap", b"j516sap", b"j514cap", b"j516cap", b"j514map", b"j516map",
    b"j604ap", b"j713ap", b"j715ap", b"j614sap", b"j616sap", b"j614cap", b"j616cap",
]
for bin_rel in ("Contents/MacOS/os-gui", "Contents/MacOS/os-install"):
    blob = (app / bin_rel).read_bytes()
    assert pubkey in blob, f"embedded ML-DSA-87 release public key missing from {bin_rel}"
    assert b"j616c-os-release-v4-mldsa87" in blob, f"ML-DSA-87 context missing from {bin_rel}"
    for dc in expected_device_classes:
        assert dc in blob, f"board device_class {dc.decode()} missing from Darwin {bin_rel}"

rec_blob = (rec / "Contents/MacOS/os-recovery").read_bytes()
for dc in (b"j293ap", b"j314sap", b"j316cap", b"j616cap"):
    assert dc in rec_blob, f"board device_class {dc.decode()} missing from Darwin os-recovery"
print("Mach-O CodeDirectory 4 KiB page hashes, Info/Resources slots, CodeResources & 29-board catalog VERIFIED")
VERIFY_PY

if [[ -n "$EXPORT_ZIP" ]]; then
    mkdir -p "$(dirname "$EXPORT_ZIP")"
    rm -f "$EXPORT_ZIP"
    (
        cd "$OUT_DIR"
        "$ZIP_BIN" -qry "$EXPORT_ZIP" "Install OS.app"
    )
    echo "=== Exported universal signed app template -> $EXPORT_ZIP ==="
    ls -lh "$EXPORT_ZIP"
fi

echo "=== Built & verified universal M1–M4 Install OS.app at $APP_BUNDLE ==="
