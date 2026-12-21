#!/usr/bin/env bash
# Stage this Mac's tuning for os-firstboot from a pinned Apple restore image.
set -euo pipefail
umask 077

usage() {
  echo "Usage: $0 --out <firmware-staging-dir> [--speakerguardd <trusted-checkout>] [--ipsw <url>]"
}

OUT_DIR=""
SG_DIR=""
IPSW_URL=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT_DIR="${2:?missing output directory}"; shift 2 ;;
    --speakerguardd) SG_DIR="${2:?missing source directory}"; shift 2 ;;
    --ipsw) IPSW_URL="${2:?missing IPSW URL}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done
if [[ -z "$OUT_DIR" ]]; then
  usage >&2
  exit 2
fi
if [[ "$(uname -s)" != Darwin ]]; then
  echo "ERROR: collect-macos-speaker-tuning.sh must be run on macOS." >&2
  exit 1
fi

# Must match nixos-aurora's speaker-upgrade pin. Check before executing
# anything from the archive. A local checkout is an explicit developer override.
REV=c147e6f6b276911660291bc34ce33c988243da15
SHA256=c1801b3df6a66d2f86f2dfe8ae7343afa9a87643abc0bafe27a0917952b8eafe
TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT
if [[ -z "$SG_DIR" ]]; then
  (
    cd "$TMPDIR_WORK"
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 3 -o source.tar.gz \
      "https://codeload.github.com/aurora-silicon/speakerguardd/tar.gz/$REV"
    printf '%s  source.tar.gz\n' "$SHA256" | shasum -a 256 -c -
    tar -xzf source.tar.gz "speakerguardd-$REV/packaging/upgrade"
  )
  SG_DIR="$TMPDIR_WORK/speakerguardd-$REV"
fi

python3 -I -B "$(dirname "$0")/collect_macos.py" "$SG_DIR/packaging/upgrade" \
  "$OUT_DIR" "$TMPDIR_WORK" "$IPSW_URL"
