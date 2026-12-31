#!/usr/bin/env bash
# v4.1 rebuild on J616c. Default is a read-only check of the external inputs.
# Set OS_MEDIA, RELEASE_DIR or OS_QWEN4_DIR to relocate them.
set -euo pipefail
cd "$(dirname "$0")/../.."
media=${OS_MEDIA:-"/run/media/$USER/T7 Shield/artyom"}
dest=$(realpath -m "${RELEASE_DIR:-$media/releases/v4.1}")
weights=${OS_QWEN4_DIR:-/var/lib/models/qwen4-35b-a3b}
stage1="$media/os-bundle-v4-standard/m1n1.macho"
template="$media/Install-OS-app-template.zip"
action=${1:-check}
fail() { echo "rebuild: $*" >&2; exit 1; }
case "$action" in
  check|build|package) ;;
  *) fail "usage: $0 [check|build|package]" ;;
esac
(( EUID != 0 )) || fail "run as the release user, mount operations use sudo separately"
# Pin the 14:39 template, which postdates both the initial return and v4 DMGs.
printf '%s  %s\n' \
  895789252321e8c3e657f51a8a3267dbd6a0be9c07efdfd76afea412b592abb1 "$stage1" \
  1c18826a2b7f380d7ca96685e76545f8f3a3135a46db20db3c7375ba21391fad "$template" | sha256sum -c -
python3 -I -B - "$template" <<'PY'
from pathlib import Path
import sys, zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    if z.testzip():
        raise SystemExit("app archive CRC error")
    app = z.read("Install OS.app/Contents/MacOS/os-install")
    key = Path("installer/crates/os-core/src/release-mldsa87.pub").read_bytes().strip()
    if not key or not all(x in app for x in (key, b"live BSD slice", b"extract-speaker-tuning")):
        raise SystemExit("unexpected template, features or release public key")
PY
if [[ "$action" != package ]]; then
  python3 -I -B system/llm/os-qwen.py verify --from-dir "$weights"
  echo "Stage 1, app template and models verified. Output directory: $dest"
  [[ "$action" == build ]] || exit 0
  [[ ! -e "$dest" ]] || fail "choose an unused RELEASE_DIR"
  nix flake check "path:$PWD/system"
  cargo test --locked --manifest-path installer/Cargo.toml -p os-core -p os-install
  mkdir -p "$(dirname "$dest")"
  mkdir "$dest"
  for edition in standard full; do
    bundle="$dest/os-bundle-$edition"
    args=()
    if [[ "$edition" == full ]]; then args+=(--qwen4-dir "$weights"); fi
    ./system/build-all.sh --stage1 "$stage1" --out "$bundle" "${args[@]}"
    OS_BUNDLE_TEST_DIR="$bundle" cargo test --locked --manifest-path installer/Cargo.toml \
      -p os-core real_bundle_m1n1_and_boot_bin_roundtrip
  done
  cmp "$dest/os-bundle-standard/boot.bin" "$dest/os-bundle-full/boot.bin"
  exit 0
fi

# Signing is separate from the build. Never stage a private key into an image.
key=$(realpath -e "${SIGNING_KEY:-$HOME/.config/os-release/release-mldsa87.key}")
[[ "$key" == *.key && -f "$key" && -O "$key" && $(stat -c %a "$key") == 600 ]] || fail "expected a private, user-owned 0600 .key file"
cmp "${key%.key}.pub" installer/crates/os-core/src/release-mldsa87.pub
for edition in standard full; do
  (cd "$dest/os-bundle-$edition" && sha256sum -c SHA256SUMS)
  cmp "$stage1" "$dest/os-bundle-$edition/m1n1.macho"
done
cmp "$dest/os-bundle-standard/boot.bin" "$dest/os-bundle-full/boot.bin"
cargo build --locked --release --manifest-path installer/Cargo.toml -p os-install
signer=$(realpath -e "${CARGO_TARGET_DIR:-installer/target}/release/os-install")
out="$dest/installers"
mkdir "$out"
for edition in standard full; do
  nix shell --inputs-from "path:$PWD/system" nixpkgs#hfsprogs nixpkgs#unzip -c \
    ./installer/scripts/make-dmg-linux.sh --bundle-dir "$dest/os-bundle-$edition" \
    --app-template "$template" --os-install-bin "$signer" --signing-key "$key" \
    --"$edition" --out-dir "$out"
done
(
  cd "$out"
  sha256sum J616c-OS-{standard,full}.dmg > SHA256SUMS
  sha512sum J616c-OS-{standard,full}.dmg > SHA512SUMS
  "$signer" --sign-manifest SHA512SUMS --signing-key "$key"
  "$signer" --verify-manifest .
)
