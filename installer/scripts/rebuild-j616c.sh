#!/usr/bin/env bash
# Compatibility release wrapper (formerly J616c v4.1 rebuild). Defaults to a read-only
# check of external inputs and uses unpadded `aura-boot.macho` unless `--stage1` / `STAGE1`
# is supplied. Set OS_MEDIA, RELEASE_DIR, OS_QWEN4_DIR, or STAGE1 to override.
set -euo pipefail
cd "$(dirname "$0")/../.."
media=${OS_MEDIA:-"/run/media/$USER/T7 Shield/artyom"}
dest=$(realpath -m "${RELEASE_DIR:-$media/releases/v4.1}")
weights=${OS_QWEN4_DIR:-/var/lib/models/qwen4-35b-a3b}
stage1=${STAGE1:-""}
template="$media/Install-OS-app-template.zip"
action=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    check|build|package)
      [[ -z "$action" ]] || { echo "rebuild: unexpected extra action: $1" >&2; exit 2; }
      action="$1"; shift ;;
    --stage1)
      stage1="$2"; shift 2 ;;
    -h|--help)
      echo "usage: $0 [check|build|package] [--stage1 <path/to/m1n1.macho>]"
      exit 0 ;;
    *)
      echo "rebuild: usage: $0 [check|build|package] [--stage1 <path/to/m1n1.macho>]" >&2
      exit 2 ;;
  esac
done
action=${action:-check}

fail() { echo "rebuild: $*" >&2; exit 1; }
(( EUID != 0 )) || fail "run as the release user, mount operations use sudo separately"

if [[ -n "$stage1" ]]; then
  stage1=$(realpath -e -- "$stage1")
  [[ -s "$stage1" ]] || fail "stage1 file is empty: $stage1"
fi

if [[ -f "$template" ]]; then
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
elif [[ "$action" == package ]]; then
  fail "missing app template: $template"
else
  echo "rebuild: warning: app template not found at $template (skipping template check)" >&2
fi

if [[ "$action" != package ]]; then
  python3 -I -B system/llm/os-qwen.py verify --from-dir "$weights"
  echo "Stage 1 (${stage1:-default unpadded aura-boot.macho}) and models verified. Output directory: $dest"
  [[ "$action" == build ]] || exit 0
  [[ ! -e "$dest" ]] || fail "choose an unused RELEASE_DIR"
  nix flake check --no-build "path:$PWD/system"
  cargo test --locked --manifest-path installer/Cargo.toml --workspace
  mkdir -p "$(dirname "$dest")"
  mkdir "$dest"
  for edition in standard full; do
    bundle="$dest/os-bundle-$edition"
    args=()
    if [[ -n "$stage1" ]]; then args+=(--stage1 "$stage1"); fi
    if [[ "$edition" == full ]]; then args+=(--qwen4-dir "$weights"); fi
    ./system/build-all.sh --out "$bundle" "${args[@]}"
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
  if [[ -n "$stage1" ]]; then
    cmp "$stage1" "$dest/os-bundle-$edition/m1n1.macho"
  else
    [[ -s "$dest/os-bundle-$edition/m1n1.macho" ]] || fail "missing m1n1.macho in $dest/os-bundle-$edition"
  fi
done
cmp "$dest/os-bundle-standard/boot.bin" "$dest/os-bundle-full/boot.bin"
cmp "$dest/os-bundle-standard/m1n1.macho" "$dest/os-bundle-full/m1n1.macho"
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
  sha256sum NixOS-MacBook-{standard,full}.dmg > SHA256SUMS
  sha512sum NixOS-MacBook-{standard,full}.dmg > SHA512SUMS
  "$signer" --sign-manifest SHA512SUMS --signing-key "$key"
  "$signer" --verify-manifest .
)
