"""Collect only this Mac's tuning, using the same reader as Linux."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile


def stage(out, work, url):
    from aurora_speaker_upgrade import collect, ipsw
    from aurora_speaker_upgrade.asahi_firmware import audio_tuning as audio

    destination = out / "apple" / audio.FALLBACK_DIR
    if os.path.lexists(destination):
        raise ValueError(f"{destination} already exists, choose a clean staging directory")
    props = audio.probe()
    board, uid = audio.probe_identity()
    acoustic = audio.acoustic_id(props[0]) if props else None
    if not board or not uid or not acoustic or not props[1]:
        raise ValueError("missing board, unit identity, acoustic ID or speaker calibration")
    print(f"[speaker-tuning] collecting {board} AID{acoustic}")
    volume, ranges, build, _ = ipsw.open_system(board, url=url)
    root = work / "stage"
    root.mkdir()
    collect.stage(volume, acoustic, str(root))
    version = plistlib.loads((root / collect.SYSTEM_VERSION).read_bytes())
    if version.get("ProductBuildVersion") != build:
        raise ValueError("staged System version differs from the pinned build")

    def probe(argv, **kwargs):
        # Only per-unit ioreg values come from the live Mac. os_build()
        # decodes bytes, like subprocess.run without text=True.
        if argv == ["sysctl", "-n", "kern.osversion"]:
            return subprocess.CompletedProcess(argv, 0, (build + "\n").encode("ascii"), b"")
        return subprocess.run(argv, **kwargs)

    bundle = audio.AudioTuningFWCollection(
        tunings_root=str(root / collect.TUNINGS), audiodsp=collect.audiodsp_path(str(root)),
        run=probe, buzzkill=True,
    ).bundle
    if not bundle or bundle.get(audio.SPTS) != props[1]:
        raise ValueError("collection failed or calibration changed")
    meta = json.loads(bundle[audio.MANIFEST])
    if (meta.get("unit_id"), meta.get("board"), meta.get("acoustic_id"),
            meta.get("macos_build")) != (uid, board, acoustic, build):
        raise ValueError("collected identity or macOS build changed")
    if (not collect.valid_speaker_id(meta.get("speaker_id"))
            and collect.selects_by_speaker_id(bundle[audio.DATABASE])):
        raise ValueError("this tuning needs a known speaker ID")
    if collect.lsm2_fill.needs_fill(bundle):
        print("[speaker-tuning] Linux will need network access to derive the short preset data")

    # Publish only a complete bundle which survives the upstream re-reader.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / audio.FALLBACK_DIR
        collect.write_bundle(bundle, str(staged))
        if audio.AudioTuningFWCollection(path=tmp).bundle != bundle:
            raise ValueError("staged speaker tuning failed verification")
        staged.rename(destination)
    print(f"[speaker-tuning] wrote {len(bundle)} files ({ranges.fetched >> 20} MiB fetched) "
          f"to {destination}")


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    try:
        stage(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4] or None)
    except (ImportError, OSError, ValueError) as error:
        sys.exit(f"speaker-tuning: {error}")
