#!/usr/bin/env bash
# Collect this Mac's speakerguardd v2 tuning bundle during the macOS install phase,
# using aurora-silicon/speakerguardd's authenticated 27.2 IPSW range stager +
# local IODeviceTree per-unit calibration (speaker-thiele-small, board, unit_id).
#
# Output layout:
#   <OUT_DIR>/apple/audio-tuning/{manifest.json, AID<n>/..., ...}
#
# Drop <OUT_DIR>/apple/audio-tuning into <ESP>/os-firstboot/firmware/apple/audio-tuning
# (or pack under apple/audio-tuning/ in <ESP>/os-firstboot/firmware.tar).
# On first Linux boot, os-firstboot unpacks it into /var/lib/os/firmware/apple/audio-tuning
# and configures speakerguardd v2 offline before greetd/PipeWire start.
#
# Usage (on macOS, Apple Silicon):
#   ./system/audio/collect-macos-speaker-tuning.sh --out /Volumes/EFI/os-firstboot/firmware
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ERROR: collect-macos-speaker-tuning.sh must be run on macOS (Darwin)." >&2
  exit 1
fi

OUT_DIR=""
SG_DIR=""
IPSW_URL=""
SPEAKERGUARDD_REF="${SPEAKERGUARDD_REF:-main}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) OUT_DIR="$2"; shift 2 ;;
    --speakerguardd) SG_DIR="$2"; shift 2 ;;
    --ipsw) IPSW_URL="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$OUT_DIR" ]]; then
  echo "Usage: $0 --out <firmware-staging-dir> [--speakerguardd <dir>] [--ipsw <url>]" >&2
  exit 2
fi

TMPDIR_WORK="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_WORK"' EXIT

if [[ -z "$SG_DIR" ]]; then
  SG_DIR="$TMPDIR_WORK/speakerguardd"
  echo "[speaker-tuning] fetching aurora-silicon/speakerguardd ($SPEAKERGUARDD_REF)..."
  git clone --depth=1 --branch "$SPEAKERGUARDD_REF" \
    https://github.com/aurora-silicon/speakerguardd.git "$SG_DIR"
fi

mkdir -p "$OUT_DIR"

python3 - "$SG_DIR/packaging/upgrade" "$OUT_DIR" "$TMPDIR_WORK" "$IPSW_URL" <<'PY'
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

upgrade_pkg = Path(sys.argv[1])
out_dir = Path(sys.argv[2])
work_dir = Path(sys.argv[3])
ipsw_url = sys.argv[4] or None

sys.path.insert(0, str(upgrade_pkg))

from aurora_speaker_upgrade import collect, ipsw
from aurora_speaker_upgrade.asahi_firmware import audio_tuning, lsm2_lattice

props = audio_tuning.probe()
if props is None:
    raise SystemExit("ERROR: could not read acoustic-id from IODeviceTree on this Mac")
acoustic = audio_tuning.acoustic_id(props[0])
if acoustic is None:
    raise SystemExit("ERROR: malformed acoustic-id in IODeviceTree")

board, uid = audio_tuning.probe_identity()
if not board:
    raise SystemExit("ERROR: could not read board target-type from IODeviceTree")

print(f"[speaker-tuning] detected board={board} AID{acoustic} unit_id={(uid or 'none')[:12]}...")

vol, rng, build, url = ipsw.open_system(board, url=ipsw_url)
print(f"[speaker-tuning] staging AID{acoustic} + AudioDSP from macOS {build} ({url.rsplit('/', 1)[-1]})...")

stage = work_dir / "stage"
stage.mkdir(parents=True, exist_ok=True)
collect.stage(vol, acoustic, str(stage))

# Answer sysctl kern.osversion with the staged 27.2 IPSW build (not the host
# macOS version), while delegating ioreg probes directly to this Mac's IODeviceTree.
def run_with_ipsw_build(argv, **kw):
    if argv[:1] == ["sysctl"] and "kern.osversion" in argv:
        return SimpleNamespace(returncode=0, stdout=f"{build}\n", stderr="")
    return subprocess.run(argv, **kw)

tunings_rel = audio_tuning.TUNINGS_ROOT.lstrip("/")
audiodsp_rel = lsm2_lattice.AUDIODSP.lstrip("/")

col = audio_tuning.AudioTuningFWCollection(
    tunings_root=str(stage / tunings_rel),
    audiodsp=str(stage / audiodsp_rel),
    run=run_with_ipsw_build,
)
fwfiles = col.files()
if not fwfiles:
    raise SystemExit("ERROR: AudioTuningFWCollection produced an empty bundle")

written = 0
for rel_path, fw in fwfiles:
    dst = out_dir / rel_path
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(fw.data)
    written += 1

print(f"[speaker-tuning] wrote {written} files ({rng.fetched >> 20} MiB fetched) -> {out_dir / 'apple/audio-tuning'}")
PY
