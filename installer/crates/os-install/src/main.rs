mod firmware;
mod install;
mod speaker;
mod stream;

use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use clap::Parser;

use os_core::hardware::{detect_mac_hardware, lookup_board};
use os_core::verify::{
    generate_keypair, sign_manifest_bytes, verify_bundle_manifest, SHA512SUMS_PUB_FILENAME,
    SHA512SUMS_SIG_FILENAME,
};

use crate::firmware::{
    build_native_firmware_tar, discover_native_firmware_for_board, MACOS_SYSTEM_FIRMWARE_ROOT,
};
use crate::install::{run_inspect, run_install, InstallOptions};

/// 100% Rust miniature macOS installer for M1–M4 MacBooks (macOS 27.2+ stub).
#[derive(Debug, Parser)]
#[command(name = "os-install", version, about)]
struct Cli {
    /// Target internal disk (default: disk0).
    #[arg(long, default_value = "disk0")]
    disk: String,

    /// Read-only inspection of GPT free space, APFS Volume Groups, settings, and firmware.
    #[arg(long)]
    inspect: bool,

    /// Validate all invariants and print planned actions without modifying any disk.
    #[arg(long)]
    dry_run: bool,

    /// Generate an ML-DSA-87 (FIPS 204, CNSA 2.0) release signing keypair (`release-mldsa87.key` + `release-mldsa87.pub`) in `<DIR>`.
    #[arg(long)]
    keygen: Option<PathBuf>,

    /// Sign a `SHA512SUMS` manifest file with pure ML-DSA-87 (requires `--signing-key`).
    #[arg(long)]
    sign_manifest: Option<PathBuf>,

    /// Path to ML-DSA-87 signing key file (base64) for `--sign-manifest`.
    #[arg(long)]
    signing_key: Option<PathBuf>,

    /// Verify a bundle directory's `SHA512SUMS` + `SHA512SUMS.sig` and exit.
    #[arg(long)]
    verify_manifest: Option<PathBuf>,

    /// ML-DSA-87 verifying key (base64 or path to `.pub` file).
    #[arg(long)]
    verifying_key: Option<String>,

    /// Allow an unsigned bundle (only when `SHA512SUMS.sig` is absent; for local dev only).
    #[arg(long)]
    allow_unsigned_dev: bool,

    /// Extract board-matched Wi-Fi, Bluetooth, trackpad, Touch Bar, and camera ISP/ANE firmware natively from macOS into `<OUT.tar>` and exit.
    #[arg(long)]
    extract_firmware: Option<PathBuf>,

    /// Optional board override (e.g. `j313`, `j413`, `j616c`) for `--extract-firmware` (defaults to detected Mac).
    #[arg(long)]
    board: Option<String>,

    /// Collect this Mac's verified `apple/audio-tuning/` speaker protection bundle from Apple's pinned IPSW into `<OUT_DIR>` and exit.
    #[arg(long)]
    extract_speaker_tuning: Option<PathBuf>,

    /// Internal helper: unwrap an Apple FCS AEA1 key via HPKE P-256 (reads JSON from stdin, prints 64-hex key).
    #[arg(long, hide = true)]
    hpke_unwrap_fcs: bool,

    /// Bundle directory containing `SHA512SUMS`, `m1n1.macho`, `boot.bin`, `os-rootfs.img.zst`, `os-rootfs.json`.
    #[arg(long)]
    bundle_dir: Option<PathBuf>,

    /// Optional local weights directory (`full` DMG) to stage into `<ESP>/os-firstboot/weights/`.
    #[arg(long)]
    weights_dir: Option<PathBuf>,

    /// Target stub APFS Volume Group name or VGID (hard-refuses Macintosh HD).
    #[arg(long)]
    stub: Option<String>,

    /// Existing ESP device identifier (e.g. disk0s4).
    #[arg(long)]
    esp_disk: Option<String>,

    /// Existing Linux rootfs partition identifier (e.g. disk0s6).
    #[arg(long)]
    linux_disk: Option<String>,

    /// Path to zstd-compressed ext4 rootfs image (`os-rootfs.img.zst`).
    #[arg(long)]
    rootfs: Option<PathBuf>,

    /// Path to Stage 1 `m1n1.macho` to stamp.
    #[arg(long)]
    stage1_macho: Option<PathBuf>,

    /// Path to Stage 2 `boot.bin` to patch (`root=PARTUUID=...`) and verify.
    #[arg(long)]
    stage2_boot_bin: Option<PathBuf>,

    /// Path to `Finish OS Install.app` bundle to stage onto `<Stub> - Data/` and `<ESP>/os-recovery/`.
    #[arg(long)]
    recovery_app: Option<PathBuf>,

    /// Local directories to search for Apple firmware (`vendorfw/firmware.tar` preferred).
    #[arg(long = "firmware-dir")]
    firmware_dirs: Vec<PathBuf>,

    /// Create a fresh minimal macOS 27.2.1 (26B131) `NixOS` APFS stub via HTTP Range IPSW (default when `--stub` is omitted).
    #[arg(long)]
    create_minimal_stub: bool,

    /// Path to NixOS `.icns` icon to install as `<Stub>/.VolumeIcon.icns`.
    #[arg(long)]
    volume_icon: Option<PathBuf>,

    /// Optional path to `Install macOS.app` to create a 27.2+ stub via `startosinstall`.
    #[arg(long)]
    create_stub_installer: Option<PathBuf>,

    /// Create 500 MiB FAT32 ESP + Linux ext4 partition in contiguous free space after APFS.
    #[arg(long)]
    create_partitions: bool,

    /// macOS Admin username for `bless --setBoot` stub pairing (used with `--bless-pass-file`).
    #[arg(long)]
    bless_user: Option<String>,

    /// Path to a `0600` file containing the macOS Admin password for `bless --setBoot` (deleted immediately after read).
    #[arg(long)]
    bless_pass_file: Option<PathBuf>,
}

fn resolve_key_arg(raw: &str) -> Result<String> {
    let p = Path::new(raw);
    if p.is_file() {
        Ok(std::fs::read_to_string(p)?.trim().to_string())
    } else {
        Ok(raw.trim().to_string())
    }
}

fn main() -> Result<()> {
    let cli = Cli::parse();

    if let Some(ref key_dir) = cli.keygen {
        std::fs::create_dir_all(key_dir)?;
        let (sk_b64, pk_b64) = generate_keypair()?;
        let sk_path = key_dir.join("release-mldsa87.key");
        let pk_path = key_dir.join("release-mldsa87.pub");
        std::fs::write(&sk_path, format!("{sk_b64}\n"))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&sk_path, std::fs::Permissions::from_mode(0o600));
        }
        std::fs::write(&pk_path, format!("{pk_b64}\n"))?;
        println!(
            "Generated ML-DSA-87 (FIPS 204, CNSA 2.0) keypair:\n  private: {}\n  public:  {}",
            sk_path.display(),
            pk_path.display()
        );
        return Ok(());
    }

    if let Some(ref sums_path) = cli.sign_manifest {
        let sk_path = cli
            .signing_key
            .as_deref()
            .context("--sign-manifest requires --signing-key <release-mldsa87.key>")?;
        let sk_b64 = std::fs::read_to_string(sk_path)
            .with_context(|| format!("failed reading signing key {}", sk_path.display()))?;
        let manifest_bytes = std::fs::read(sums_path)
            .with_context(|| format!("failed reading manifest {}", sums_path.display()))?;
        let sig_b64 = sign_manifest_bytes(&manifest_bytes, &sk_b64)?;

        let parent = sums_path.parent().unwrap_or_else(|| Path::new("."));
        let sig_path = parent.join(SHA512SUMS_SIG_FILENAME);
        std::fs::write(&sig_path, format!("{sig_b64}\n"))?;

        let pub_sibling = sk_path.with_extension("pub");
        if pub_sibling.is_file() {
            std::fs::copy(&pub_sibling, parent.join(SHA512SUMS_PUB_FILENAME))?;
        }
        println!("Signed {} -> {} (ML-DSA-87)", sums_path.display(), sig_path.display());
        return Ok(());
    }

    let verifying_key = cli
        .verifying_key
        .as_deref()
        .map(resolve_key_arg)
        .transpose()?;

    if let Some(ref bdir) = cli.verify_manifest {
        let ver = verify_bundle_manifest(bdir, verifying_key.as_deref(), cli.allow_unsigned_dev)?;
        println!(
            "Manifest OK: {} files verified (sha512 + mldsa87_sig={})",
            ver.files_verified, ver.signature_verified
        );
        return Ok(());
    }

    if cli.hpke_unwrap_fcs {
        use base64::Engine as _;
        use std::io::Read;
        #[derive(serde::Deserialize)]
        struct Req {
            pem: String,
            enc_b64: String,
            wrapped_b64: String,
        }
        let mut raw = String::new();
        std::io::stdin().read_to_string(&mut raw)?;
        let req: Req = serde_json::from_str(&raw)?;
        let b64 = base64::engine::general_purpose::STANDARD;
        let enc = b64.decode(req.enc_b64.trim())?;
        let wrapped = b64.decode(req.wrapped_b64.trim())?;
        let key = os_core::ipsw::unwrap_aea1_key_hpke(&req.pem, &enc, &wrapped)?;
        println!("{}", hex::encode(key));
        return Ok(());
    }

    if let Some(ref out_dir) = cli.extract_speaker_tuning {
        let dest = crate::speaker::collect_speaker_tuning_from_ipsw(out_dir, None)?;
        println!("Staged verified speaker tuning -> {}", dest.display());
        return Ok(());
    }

    if let Some(ref out_tar) = cli.extract_firmware {
        let spec = if let Some(ref board_name) = cli.board {
            *lookup_board(board_name)
                .with_context(|| format!("unsupported board `{board_name}`"))?
        } else {
            detect_mac_hardware()
                .context("failed detecting Mac hardware for --extract-firmware (pass --board <board> to override)")?
                .spec
        };
        let plan = discover_native_firmware_for_board(Path::new(MACOS_SYSTEM_FIRMWARE_ROOT), &spec)
            .with_context(|| {
                format!(
                    "no firmware found for {} ({}) in {}",
                    spec.board, spec.brcm_board_type, MACOS_SYSTEM_FIRMWARE_ROOT
                )
            })?;
        let count = build_native_firmware_tar(&plan, out_tar)?;
        println!(
            "Extracted {} entries for {} ({} wifi + {} bt + {} symlinks) -> {}",
            count,
            plan.board,
            plan.wifi_files.len(),
            plan.bt_files.len(),
            plan.symlinks.len(),
            out_tar.display()
        );
        return Ok(());
    }

    let mut fw_roots = cli.firmware_dirs;
    if fw_roots.is_empty() {
        fw_roots.push(PathBuf::from("/Volumes/EFI - AUROR"));
        fw_roots.push(PathBuf::from("/Volumes/EFI"));
    }

    // Auto-discover sibling `.bundle` next to `Install OS.app` when `--bundle-dir` is omitted.
    let bundle_dir = cli.bundle_dir.or_else(|| {
        let exe = std::env::current_exe().ok()?;
        let dmg_hidden = exe
            .parent()?
            .parent()?
            .parent()?
            .parent()?
            .join(".bundle");
        if dmg_hidden.is_dir() {
            return Some(dmg_hidden);
        }
        None
    });

    if cli.inspect {
        return run_inspect(
            &cli.disk,
            &fw_roots,
            cli.board.as_deref(),
            bundle_dir.as_deref(),
            verifying_key.as_deref(),
            cli.allow_unsigned_dev,
        );
    }

    // Auto-fill bundle paths when bundle_dir is available
    let bundle = bundle_dir.as_deref();
    let rootfs = cli
        .rootfs
        .or_else(|| bundle.map(|b| b.join("os-rootfs.img.zst")));
    let stage1_macho = cli
        .stage1_macho
        .or_else(|| bundle.map(|b| b.join("m1n1.macho")));
    let stage2_boot_bin = cli
        .stage2_boot_bin
        .or_else(|| bundle.map(|b| b.join("boot.bin")));
    let recovery_app = cli.recovery_app.or_else(|| {
        bundle
            .map(|b| b.join("Finish OS Install.app"))
            .filter(|p| p.is_dir())
    });

    let create_minimal_stub = cli.create_minimal_stub || (cli.stub.is_none() && cli.create_stub_installer.is_none());

    let opts = InstallOptions {
        disk: cli.disk,
        stub_target: cli.stub,
        esp_disk: cli.esp_disk,
        linux_disk: cli.linux_disk,
        rootfs_zst: rootfs,
        stage1_macho,
        stage2_boot_bin,
        recovery_app,
        bundle_dir,
        weights_dir: cli.weights_dir,
        verifying_key,
        allow_unsigned_dev: cli.allow_unsigned_dev,
        firmware_search_roots: fw_roots,
        create_stub_installer: cli.create_stub_installer,
        create_minimal_stub,
        volume_icon_icns: cli.volume_icon,
        create_partitions: cli.create_partitions,
        bless_user: cli.bless_user,
        bless_pass_file: cli.bless_pass_file,
        dry_run: cli.dry_run,
    };

    run_install(&opts)
}
