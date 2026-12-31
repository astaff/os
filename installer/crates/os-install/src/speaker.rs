use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{bail, Context, Result};
use sha2::{Digest, Sha256};

/// Pinned `aurora-silicon/speakerguardd` revision matching `system/audio/collect-macos-speaker-tuning.sh`.
pub const SPEAKERGUARDD_REV: &str = "2be6c1831cd503a1f8ff9d3e816c35935c02aeaa";
pub const SPEAKERGUARDD_TAR_SHA256: &str =
    "aa2ff32c7d2dcf9c9289abf7af7db34edf136c06dd4902dac9251396021bd7cf";

/// Embedded macOS stdlib-only wrapper around `aurora_speaker_upgrade` that replaces
/// Python `cryptography` with macOS `CommonCrypto` (AES-256-CTR) + `os-install --hpke-unwrap-fcs`
/// (pure-Rust HPKE P-256/AES-256-GCM), requiring zero `pip`/`brew` packages on factory Macs.
const COLLECT_MACOS_NATIVE_PY: &str = r#"
import base64
import ctypes
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile


def _install_macos_crypto_shim(os_install_bin: str):
    from aurora_speaker_upgrade.asahi_firmware import aea_ro

    cc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    cc.CCCryptorCreateWithMode.restype = ctypes.c_int32
    cc.CCCryptorCreateWithMode.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    ]
    cc.CCCryptorUpdate.restype = ctypes.c_int32
    cc.CCCryptorUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    cc.CCCryptorRelease.restype = ctypes.c_int32
    cc.CCCryptorRelease.argtypes = [ctypes.c_void_p]

    def macos_ctr(material, data):
        if not data:
            return b""
        key = material[32:64]
        iv = material[64:80]
        ref = ctypes.c_void_p()
        # kCCDecrypt=1, kCCModeCTR=4, kCCAlgorithmAES=0, ccNoPadding=0, kCCModeOptionCTR_BE=2
        st = cc.CCCryptorCreateWithMode(
            1, 4, 0, 0, iv, key, len(key), None, 0, 0, 2, ctypes.byref(ref)
        )
        if st != 0:
            raise aea_ro.AeaError(f"CommonCrypto CCCryptorCreateWithMode failed: {st}")
        try:
            out = ctypes.create_string_buffer(len(data))
            moved = ctypes.c_size_t(0)
            st = cc.CCCryptorUpdate(ref, data, len(data), out, len(data), ctypes.byref(moved))
            if st != 0 or moved.value != len(data):
                raise aea_ro.AeaError(f"CommonCrypto CCCryptorUpdate failed: st={st} moved={moved.value}")
            return out.raw[:moved.value]
        finally:
            cc.CCCryptorRelease(ref)

    def macos_unwrap(md, release_key_pem):
        try:
            resp = json.loads(md["com.apple.wkms.fcs-response"])
            enc_b64 = resp["enc-request"]
            wrapped_b64 = resp["wrapped-key"]
        except (KeyError, ValueError, TypeError):
            raise aea_ro.AeaError("invalid FCS response") from None
        req = json.dumps({
            "pem": release_key_pem.decode("ascii"),
            "enc_b64": enc_b64,
            "wrapped_b64": wrapped_b64,
        }).encode("utf-8")
        proc = subprocess.run(
            [os_install_bin, "--hpke-unwrap-fcs"],
            input=req,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            raise aea_ro.AeaError(
                f"HPKE unwrap helper failed: {proc.stderr.decode('utf-8', 'replace').strip()}"
            )
        return bytes.fromhex(proc.stdout.decode("ascii").strip())

    aea_ro.ctr = macos_ctr
    aea_ro.unwrap = macos_unwrap


def stage(out: Path, work: Path, os_install_bin: str, url):
    _install_macos_crypto_shim(os_install_bin)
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
    print(f"[speaker-tuning] collecting {board} AID{acoustic} via pinned IPSW HTTP Range...")
    volume, ranges, build, _ = ipsw.open_system(board, url=url)
    root = work / "stage"
    root.mkdir()
    collect.stage(volume, acoustic, str(root))
    version = plistlib.loads((root / collect.SYSTEM_VERSION).read_bytes())
    if version.get("ProductBuildVersion") != build:
        raise ValueError("staged System version differs from the pinned build")

    def probe(argv, **kwargs):
        if argv == ["sysctl", "-n", "kern.osversion"]:
            return subprocess.CompletedProcess(argv, 0, (build + "\n").encode("ascii"), b"")
        return subprocess.run(argv, **kwargs)

    bundle = audio.AudioTuningFWCollection(
        tunings_root=str(root / collect.TUNINGS),
        audiodsp=collect.audiodsp_path(str(root)),
        run=probe,
        buzzkill=True,
    ).bundle
    if not bundle or bundle.get(audio.SPTS) != props[1]:
        raise ValueError("collection failed or calibration changed")
    meta = json.loads(bundle[audio.MANIFEST])
    if (
        meta.get("unit_id"),
        meta.get("board"),
        meta.get("acoustic_id"),
        meta.get("macos_build"),
    ) != (uid, board, acoustic, build):
        raise ValueError("collected identity or macOS build changed")
    if (
        not collect.valid_speaker_id(meta.get("speaker_id"))
        and collect.selects_by_speaker_id(bundle[audio.DATABASE])
    ):
        raise ValueError("this tuning needs a known speaker ID")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / audio.FALLBACK_DIR
        collect.write_bundle(bundle, str(staged))
        if audio.AudioTuningFWCollection(path=tmp).bundle != bundle:
            raise ValueError("staged speaker tuning failed verification")
        staged.rename(destination)
    print(
        f"[speaker-tuning] staged {len(bundle)} files ({ranges.fetched >> 20} MiB fetched) "
        f"-> {destination}"
    )


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    try:
        stage(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5] or None)
    except (ImportError, OSError, ValueError) as error:
        sys.exit(f"speaker-tuning: {error}")
"#;

/// Collects this Mac's verified `apple/audio-tuning/` speaker protection bundle from
/// Apple's pinned restore image via HTTP Range (using pinned `aurora-silicon/speakerguardd`
/// verified by SHA-256 + macOS `CommonCrypto` + `os-install --hpke-unwrap-fcs`).
///
/// Writes into `<out_firmware_dir>/apple/audio-tuning/` so NixOS `os-firstboot` imports it
/// into `/var/lib/os/firmware/apple/audio-tuning/` and `aurora-speaker-upgrade` provisions
/// speakers offline on boot 1 with zero login delay.
pub fn collect_speaker_tuning_from_ipsw(
    out_firmware_dir: &Path,
    ipsw_url: Option<&str>,
) -> Result<PathBuf> {
    let exe = std::env::current_exe().context("failed resolving current os-install executable")?;
    let work = std::env::temp_dir().join(format!("os-install-speaker-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&work);
    std::fs::create_dir_all(&work)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&work, std::fs::Permissions::from_mode(0o700));
    }

    let result = (|| -> Result<PathBuf> {
        let tar_path = work.join("speakerguardd.tar.gz");
        let url = format!(
            "https://codeload.github.com/aurora-silicon/speakerguardd/tar.gz/{SPEAKERGUARDD_REV}"
        );
        let dl = Command::new("/usr/bin/curl")
            .args([
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--retry",
                "3",
                "-o",
                &tar_path.to_string_lossy(),
                &url,
            ])
            .status()
            .context("failed spawning curl for pinned speakerguardd")?;
        if !dl.success() {
            bail!("curl failed downloading pinned speakerguardd ({dl})");
        }

        // Verify exact SHA-256 before executing anything from the archive
        let tar_bytes = std::fs::read(&tar_path)?;
        let actual_sha = hex::encode(Sha256::digest(&tar_bytes));
        if actual_sha != SPEAKERGUARDD_TAR_SHA256 {
            bail!(
                "pinned speakerguardd SHA-256 mismatch: expected {SPEAKERGUARDD_TAR_SHA256}, got {actual_sha}"
            );
        }

        let pkg_subdir = format!("speakerguardd-{SPEAKERGUARDD_REV}/packaging/upgrade");
        let untar = Command::new("/usr/bin/tar")
            .args([
                "-xzf",
                &tar_path.to_string_lossy(),
                "-C",
                &work.to_string_lossy(),
                &pkg_subdir,
            ])
            .status()
            .context("failed extracting speakerguardd packaging/upgrade")?;
        if !untar.success() {
            bail!("tar failed extracting {pkg_subdir} ({untar})");
        }

        let script_path = work.join("collect_macos_native.py");
        std::fs::write(&script_path, COLLECT_MACOS_NATIVE_PY)?;
        std::fs::create_dir_all(out_firmware_dir)?;

        let upgrade_dir = work.join(&pkg_subdir);
        let python_bin = if Path::new("/usr/bin/python3").is_file() {
            "/usr/bin/python3"
        } else {
            "python3"
        };

        let status = Command::new(python_bin)
            .args([
                "-I",
                "-B",
                &script_path.to_string_lossy(),
                &upgrade_dir.to_string_lossy(),
                &out_firmware_dir.to_string_lossy(),
                &work.to_string_lossy(),
                &exe.to_string_lossy(),
                ipsw_url.unwrap_or(""),
            ])
            .status()
            .with_context(|| format!("failed spawning {python_bin} for speaker-tuning collector"))?;
        if !status.success() {
            bail!("speaker-tuning collector exited with {status}");
        }

        let dest = out_firmware_dir.join("apple").join("audio-tuning");
        if !dest.is_dir() {
            bail!("speaker-tuning collector succeeded but {} is missing", dest.display());
        }
        Ok(dest)
    })();

    let _ = std::fs::remove_dir_all(&work);
    result
}
