use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;

macro_rules! progress {
    ($($arg:tt)*) => {{
        println!($($arg)*);
        let _ = std::io::stdout().flush();
    }};
}

use anyhow::{bail, Context, Result};
use indicatif::{ProgressBar, ProgressStyle};

use os_core::apfs::{
    assert_not_protected_vgid, find_macintosh_hd_vgid, list_volume_groups,
    resolve_stub_volume_group, verify_host_macos_version, verify_stub_mount_version, MacOsVersion,
    VolumeGroup,
};
use os_core::enroll::EnrollCredentials;
use os_core::esp::EspMount;
use os_core::gpt::{
    read_diskutil_info, read_gpt, resolve_live_slice_by_offset, verify_free_space_after_apfs,
    DEFAULT_SECTOR_SIZE, EFI_TYPE_GUID, LINUX_FS_TYPE_GUID, MIN_INSTALL_FREE_BYTES,
};
use os_core::hardware::{detect_mac_hardware, lookup_board};
use os_core::manifest::{
    required_free_bytes_for_bundle, required_partition_free_bytes_for_bundle, HostJson,
    InstallManifest, CANONICAL_MODEL_FILENAME,
};
use os_core::patch::{
    patch_stage2_boot_bin, prepare_stage1_for_chip, stamp_stage1_m1n1,
    verify_stage2_boot_bin_for_board,
};
use os_core::settings::harvest_macos_settings;
use os_core::stub::{
    activate_1tr_handoff, create_minimal_26b131_stub, StubCreateOptions, STUB_NAME_DEFAULT,
};
use os_core::verify::{verify_bundle_manifest_except, verify_bundle_manifest_quick};

use crate::firmware::{
    discover_firmware_source_for_board, discover_local_firmware,
    stage_local_firmware_for_board_with_roots, FirmwareSource, MACOS_SYSTEM_FIRMWARE_ROOT,
};
use crate::stream::{stream_zstd_to_raw_device, to_raw_disk_path};

/// 500 MiB ESP partition size in bytes.
pub const ESP_SIZE_BYTES: u64 = 500 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct InstallOptions {
    pub disk: String,
    pub stub_target: Option<String>,
    pub esp_disk: Option<String>,
    pub linux_disk: Option<String>,
    pub rootfs_zst: Option<PathBuf>,
    pub stage1_macho: Option<PathBuf>,
    pub stage2_boot_bin: Option<PathBuf>,
    pub recovery_app: Option<PathBuf>,
    pub bundle_dir: Option<PathBuf>,
    pub weights_dir: Option<PathBuf>,
    pub verifying_key: Option<String>,
    pub allow_unsigned_dev: bool,
    pub firmware_search_roots: Vec<PathBuf>,
    pub create_stub_installer: Option<PathBuf>,
    pub create_minimal_stub: bool,
    pub volume_icon_icns: Option<PathBuf>,
    pub create_partitions: bool,
    pub bless_user: Option<String>,
    pub bless_pass_file: Option<PathBuf>,
    pub dry_run: bool,
}

/// Read-only inspection of disk0 GPT, APFS Volume Groups, host macOS version, bundle preflight, and firmware.
pub fn run_inspect(
    disk: &str,
    firmware_roots: &[PathBuf],
    board_override: Option<&str>,
    bundle_dir: Option<&Path>,
    verifying_key: Option<&str>,
    allow_unsigned_dev: bool,
) -> Result<()> {
    println!("=== NixOS MacBook Installer — System Inspection (read-only) ===");

    // 0. Host Apple Silicon hardware detection (or explicit --board override for preflight tests)
    let target_spec = if let Some(raw_board) = board_override {
        let spec = lookup_board(raw_board)
            .with_context(|| format!("unsupported MacBook board `{raw_board}` (not in 29-board M1–M4 catalog)"))?;
        println!(
            "Mac hardware (--board override): {} (board={}, device_class={}, board_id={}, chip_id={}, brcm={}, execute_window={})",
            spec.mac_product_name,
            spec.board,
            spec.device_class,
            spec.board_id_hex(),
            spec.chip_id_hex(),
            spec.brcm_board_type,
            spec.uses_execute_window()
        );
        Some(*spec)
    } else {
        match detect_mac_hardware() {
            Ok(hw) => {
                println!(
                    "Mac hardware: {} (board={}, device_class={}, board_id={}, chip_id={}, brcm={}, execute_window={})",
                    hw.mac_product_name,
                    hw.board,
                    hw.device_class,
                    hw.board_id_hex(),
                    hw.chip_id_hex(),
                    hw.spec.brcm_board_type,
                    hw.uses_execute_window
                );
                Some(hw.spec)
            }
            Err(e) => {
                println!("Mac hardware: WARNING — {e}");
                None
            }
        }
    };

    let req_free_bytes = required_free_bytes_for_bundle(bundle_dir).max(MIN_INSTALL_FREE_BYTES);
    let req_free_gib = req_free_bytes.div_ceil(1024 * 1024 * 1024);

    // 0b. Bundle manifest + Stage 1/Stage 2 boot-chain preflight (when --bundle-dir is provided or auto-discovered)
    if let Some(bdir) = bundle_dir {
        let qv = verify_bundle_manifest_quick(bdir, verifying_key, allow_unsigned_dev)
            .with_context(|| format!("bundle manifest preflight failed for {}", bdir.display()))?;
        let sig_label = if qv.signature_verified {
            "ML-DSA-87 signature valid"
        } else {
            "unsigned-dev override"
        };
        println!(
            "Bundle manifest: {} ({sig_label}, {} files present, required free space >= {req_free_gib} GiB)",
            bdir.display(),
            qv.files_present
        );

        let m1n1_path = bdir.join("m1n1.macho");
        let boot_path = bdir.join("boot.bin");
        let m1n1_raw = std::fs::read(&m1n1_path)
            .with_context(|| format!("failed reading Stage 1 {}", m1n1_path.display()))?;
        let stamped = stamp_stage1_m1n1(&m1n1_raw, "00000000-0000-0000-0000-000000000001")
            .context("Stage 1 m1n1.macho failed AURORA-S1-CFG01 preflight")?;
        let s1_padded = if let Some(ref spec) = target_spec {
            let prep = prepare_stage1_for_chip(&stamped, spec.chip_id)
                .with_context(|| format!("Stage 1 m1n1.macho incompatible with {}", spec.chip_id_hex()))?;
            prep.is_padded()
        } else {
            false
        };

        let boot_raw = std::fs::read(&boot_path)
            .with_context(|| format!("failed reading Stage 2 {}", boot_path.display()))?;
        let s2 = verify_stage2_boot_bin_for_board(&boot_raw, target_spec.as_ref().map(|s| s.board))
            .context("Stage 2 boot.bin failed DTB/alignment preflight")?;
        println!(
            "Bundle boot chain: Stage 1 OK (execute_window_padded={s1_padded}) + Stage 2 OK ({} embedded FDTs, fdt_off=0x{:x})",
            s2.fdt_count, s2.fdt_offset
        );
    }

    // 1. Host macOS version (macOS >= 27.2 required)
    match verify_host_macos_version(Path::new("/")) {
        Ok(ver) => println!(
            "Host macOS: {} ({}) [OK >= 27.2]",
            ver.product_version, ver.build_version
        ),
        Err(e) => println!("Host macOS: UNSUPPORTED — {e} (macOS 27.2 or newer is required)"),
    }

    // 2. Disk block size & GPT free space
    let sector_size = read_diskutil_info(disk)
        .ok()
        .and_then(|i| i.block_size)
        .unwrap_or(DEFAULT_SECTOR_SIZE);
    println!("Target disk: {disk} (sector size: {sector_size} B)");

    match read_gpt(disk) {
        Ok(entries) => {
            println!("GPT entries ({}):", entries.len());
            for e in &entries {
                println!(
                    "  start={:<12} size={:<12} ({:>7.2} GiB) idx={:<4} kind={:?} {}",
                    e.start,
                    e.size,
                    e.size_gib(sector_size),
                    e.index.map(|i| i.to_string()).unwrap_or_else(|| "-".into()),
                    e.kind,
                    e.contents
                );
            }
            match verify_free_space_after_apfs(&entries, sector_size, req_free_bytes) {
                Ok(free) => println!(
                    "Contiguous free space after APFS: {:.2} GiB [OK >= {req_free_gib} GiB]",
                    free.size_gib(sector_size)
                ),
                Err(e) => println!("Contiguous free space after APFS: {e}"),
            }
        }
        Err(e) => {
            println!("GPT table: could not read `gpt -r show {disk}` ({e}) — run with sudo for raw GPT inspection.");
        }
    }

    // 3. APFS Volume Groups (graceful warning on non-macOS preflight hosts without diskutil)
    match list_volume_groups() {
        Ok(groups) => {
            let mac_hd_vgid = find_macintosh_hd_vgid(&groups);
            println!("APFS Volume Groups ({}):", groups.len());
            for vg in &groups {
                let protected = assert_not_protected_vgid(vg, &[]).is_err();
                let tag = if protected {
                    "[PROTECTED — REFUSED]"
                } else {
                    "[STUB CANDIDATE]"
                };
                println!(
                    "  {} VGID={} container={} name=\"{}\"",
                    tag,
                    vg.vgid,
                    vg.container_disk,
                    vg.display_name()
                );
                for m in &vg.members {
                    println!(
                        "      {} ({:?}) \"{}\" UUID={}",
                        m.disk, m.role, m.name, m.volume_uuid
                    );
                }
            }
            if let Some(ref vgid) = mac_hd_vgid {
                println!("Protected Macintosh HD VGID: {vgid}");
            }
        }
        Err(e) => {
            println!("APFS Volume Groups: unavailable ({e})");
        }
    }

    // 4. Local firmware discovery (Priority 1: vendorfw/firmware.tar, 2: asahi/all_firmware.tar.gz, 3: native /usr/share/firmware)
    let fw_src = match target_spec.as_ref() {
        Some(spec) => discover_firmware_source_for_board(
            firmware_roots,
            Path::new(MACOS_SYSTEM_FIRMWARE_ROOT),
            spec,
        ),
        None => discover_local_firmware(firmware_roots).map(FirmwareSource::Archive),
    };
    match fw_src {
        Some(FirmwareSource::Archive(fw)) => println!(
            "Local firmware: {} (preferred vendorfw={})",
            fw.source_path.display(),
            fw.is_vendorfw
        ),
        Some(FirmwareSource::NativeMacOs(plan)) => println!(
            "Local firmware: {} (native {} extraction: {} wifi + {} bt files, {} SKU symlinks)",
            plan.system_root.display(),
            plan.board,
            plan.wifi_files.len(),
            plan.bt_files.len(),
            plan.symlinks.len()
        ),
        None => println!(
            "Local firmware: none found in {:?} or {}",
            firmware_roots, MACOS_SYSTEM_FIRMWARE_ROOT
        ),
    }

    // 5. Harvested macOS settings (read-only, zero Keychain prompts)
    let harvested = harvest_macos_settings();
    println!(
        "Harvested settings: timezone={} locale={} language={} keyboard={}",
        harvested.timezone, harvested.locale, harvested.language, harvested.keyboard
    );

    Ok(())
}

/// Enforces that the host Mac (`host_root`, normally `/`) is running macOS `>= 27.2`.
/// Backwards compatibility with older host macOS versions is intentionally not supported.
pub fn ensure_host_macos_supported(host_root: &Path) -> Result<MacOsVersion> {
    verify_host_macos_version(host_root)
        .context("host Mac must have macOS 27.2 or newer installed before running the installer")
}

/// Runs the full installation or `--dry-run` validation pipeline.
pub fn run_install(opts: &InstallOptions) -> Result<()> {
    let mode = if opts.dry_run { "DRY-RUN" } else { "INSTALL" };
    progress!("=== NixOS MacBook Installer ({mode}) ===");

    let host_ver = ensure_host_macos_supported(Path::new("/"))?;
    progress!(
        "Verified host macOS: {} ({}) [OK >= 27.2]",
        host_ver.product_version,
        host_ver.build_version
    );

    let hw = detect_mac_hardware()
        .context("failed detecting supported Apple Silicon MacBook hardware via sysctl/ioreg")?;
    progress!(
        "Detected Mac: {} (board={}, device_class={}, board_id={}, chip_id={}, execute_window={})",
        hw.mac_product_name,
        hw.board,
        hw.device_class,
        hw.board_id_hex(),
        hw.chip_id_hex(),
        hw.uses_execute_window
    );

    // Step 0: If --bundle-dir is provided, verify ML-DSA-87 signature + SHA-512 of small files
    // up front (<1s), deferring `os-rootfs.img.zst` to single-pass on-the-fly streaming verification.
    let expected_rootfs_sha512: Option<String> = if let Some(ref bdir) = opts.bundle_dir {
        let ver = verify_bundle_manifest_except(
            bdir,
            opts.verifying_key.as_deref(),
            opts.allow_unsigned_dev,
            &["os-rootfs.img.zst"],
        )?;
        progress!(
            "[0/7] Verified bundle manifest in {} ({} files, mldsa87_sig={}, rootfs SHA-512 verified on-the-fly)",
            bdir.display(),
            ver.files_present,
            ver.signature_verified
        );
        ver.expected_digests.get("os-rootfs.img.zst").cloned()
    } else {
        None
    };

    let required_total_free = required_free_bytes_for_bundle(opts.bundle_dir.as_deref());
    let required_part_free = required_partition_free_bytes_for_bundle(opts.bundle_dir.as_deref());

    let sector_size = read_diskutil_info(&opts.disk)
        .ok()
        .and_then(|i| i.block_size)
        .unwrap_or(DEFAULT_SECTOR_SIZE);

    // Step 1: Create fresh minimal macOS 27.2.1 (26B131) `NixOS` stub via HTTP Range IPSW
    // (or use existing stub if `--create-minimal-stub` is false), then create ESP + Linux partitions.
    let stub_target = opts.stub_target.as_deref().unwrap_or(STUB_NAME_DEFAULT);

    if stub_target
        .trim()
        .to_ascii_lowercase()
        .starts_with("macintosh hd")
    {
        bail!("REFUSED: `--stub {stub_target}` targets protected Macintosh HD");
    }

    let mut created_stub_vgid: Option<String> = None;
    let mut created_preboot_mount: Option<PathBuf> = None;
    if opts.create_minimal_stub {
        let entries = read_gpt(&opts.disk)
            .with_context(|| format!("failed reading GPT on {}", opts.disk))?;
        let free = verify_free_space_after_apfs(&entries, sector_size, required_total_free)?;
        progress!(
            "[1/7] Verified {:.2} GiB contiguous free space after APFS on {} (required {:.0} GiB, start={})",
            free.size_gib(sector_size),
            opts.disk,
            required_total_free as f64 / (1024.0 * 1024.0 * 1024.0),
            free.start
        );

        let prev_slice = entries
            .iter()
            .filter(|e| e.index.is_some() && e.start < free.start)
            .max_by_key(|e| e.start)
            .and_then(|e| {
                resolve_live_slice_by_offset(&opts.disk, e.start.saturating_mul(sector_size)).ok()
            })
            .unwrap_or_else(|| "disk0s2".to_string());

        if opts.dry_run {
            progress!(
                "      [dry-run] would create 6.0 GB minimal 27.2.1 (26B131) APFS stub `{stub_target}` after {prev_slice} via HTTP Range IPSW + NixOS .VolumeIcon.icns"
            );
        } else {
            let stub_opts = StubCreateOptions {
                prev_slice,
                stub_name: stub_target.to_string(),
                volume_icon_icns: opts.volume_icon_icns.clone(),
                recovery_app: opts.recovery_app.clone(),
                identity: Some(hw.identity_query()),
                ..StubCreateOptions::default()
            };
            let created = create_minimal_26b131_stub(&stub_opts, |msg| {
                progress!("      {msg}");
            })?;
            progress!(
                "      Created minimal 27.2.1 stub `{}` VGID={} ({})",
                created.name, created.vgid, created.container_disk
            );
            created_stub_vgid = Some(created.vgid);
            created_preboot_mount = Some(created.preboot_mount);
        }
    }

    let (created_esp_disk, created_linux_disk) = if opts.create_partitions {
        let entries = read_gpt(&opts.disk)
            .with_context(|| format!("failed reading GPT on {}", opts.disk))?;
        let free = verify_free_space_after_apfs(&entries, sector_size, required_part_free)?;
        if !opts.dry_run {
            let (esp_dev, linux_dev) = create_esp_and_linux_partitions(
                &opts.disk,
                &entries,
                free.start,
                free.size,
                sector_size,
            )?;
            progress!(
                "      Created & formatted FAT32 ESP={esp_dev}, created Linux partition={linux_dev}"
            );
            (Some(esp_dev), Some(linux_dev))
        } else {
            progress!("      [dry-run] would create & format 500 MiB FAT32 ESP + Linux ext4 partition filling remaining space");
            (None, None)
        }
    } else {
        progress!("[1/7] Using existing ESP and Linux partitions (--create-partitions not set)");
        (None, None)
    };

    // Step 2: Resolve & validate macOS 27.2+ stub Volume Group (NEVER Macintosh HD, NEVER alx.sh)
    if let Some(ref installer_app) = opts.create_stub_installer {
        if !opts.dry_run {
            create_macos_stub_with_startosinstall(installer_app, stub_target)?;
        } else {
            progress!(
                "[2/7] [dry-run] would invoke startosinstall from {} onto /Volumes/{stub_target}",
                installer_app.display()
            );
        }
    }

    // Always fetch live Volume Groups *after* stub creation so a newly created stub is visible.
    let groups = list_volume_groups()?;
    let mut protected_vgids = Vec::new();
    if let Some(mac_vgid) = find_macintosh_hd_vgid(&groups) {
        protected_vgids.push(mac_vgid);
    }

    let resolve_target = created_stub_vgid.as_deref().unwrap_or(stub_target);
    let stub_vg = resolve_stub_volume_group(&groups, resolve_target, &protected_vgids)?;
    let (stub_mount, stub_data_mount) = resolve_stub_mounts(&stub_vg)?;
    let stub_ver = verify_stub_mount_version(&stub_mount)?;
    progress!(
        "[2/7] Verified stub \"{}\" VGID={} macOS {} ({}) [System={}, Data={}]",
        stub_vg.display_name(),
        stub_vg.vgid,
        stub_ver.product_version,
        stub_ver.build_version,
        stub_mount.display(),
        stub_data_mount.display()
    );

    // Step 3: Resolve ESP and Linux partition PARTUUIDs via `diskutil info` (NEVER `gpt label`)
    let (esp_disk_owned, linux_disk_owned, esp_partuuid, linux_partuuid) =
        if opts.dry_run && opts.create_partitions && opts.esp_disk.is_none() && opts.linux_disk.is_none() {
            (
                "disk0s_new_esp".to_string(),
                "disk0s_new_linux".to_string(),
                "00000000-0000-0000-0000-000000000001".to_string(),
                "00000000-0000-0000-0000-000000000002".to_string(),
            )
        } else {
            let esp_disk = created_esp_disk
                .as_deref()
                .or(opts.esp_disk.as_deref())
                .context("missing --esp-disk <disk0sM> (or pass --create-partitions)")?;
            let linux_disk = created_linux_disk
                .as_deref()
                .or(opts.linux_disk.as_deref())
                .context("missing --linux-disk <disk0sN> (or pass --create-partitions)")?;

            let esp_info = read_diskutil_info(esp_disk)?;
            let linux_info = read_diskutil_info(linux_disk)?;
            let esp_partuuid = esp_info
                .part_uuid
                .clone()
                .with_context(|| format!("ESP `{esp_disk}` missing Disk / Partition UUID"))?;
            let linux_partuuid = linux_info
                .part_uuid
                .clone()
                .with_context(|| format!("Linux partition `{linux_disk}` missing Disk / Partition UUID"))?;
            (
                esp_disk.to_string(),
                linux_disk.to_string(),
                esp_partuuid,
                linux_partuuid,
            )
        };
    let esp_disk = esp_disk_owned.as_str();
    let linux_disk = linux_disk_owned.as_str();

    progress!(
        "[3/7] Resolved PARTUUIDs: ESP={esp_disk} ({esp_partuuid}), Linux={linux_disk} ({linux_partuuid})"
    );

    // Step 4: Validate & patch Stage 2 boot.bin and Stage 1 m1n1.macho in memory first!
    let stage2_path = opts
        .stage2_boot_bin
        .as_deref()
        .context("missing --stage2-boot-bin <path/to/boot.bin>")?;
    let stage2_raw = std::fs::read(stage2_path)
        .with_context(|| format!("failed reading Stage 2 {}", stage2_path.display()))?;
    let stage2_patched = patch_stage2_boot_bin(&stage2_raw, &linux_partuuid)?;
    let stage2_insp = verify_stage2_boot_bin_for_board(&stage2_patched, Some(&hw.board))?;

    let stage1_path = opts
        .stage1_macho
        .as_deref()
        .context("missing --stage1-macho <path/to/m1n1.macho>")?;
    let stage1_raw = std::fs::read(stage1_path)
        .with_context(|| format!("failed reading Stage 1 {}", stage1_path.display()))?;
    let stage1_stamped = stamp_stage1_m1n1(&stage1_raw, &esp_partuuid)?;
    let stage1_prepared = prepare_stage1_for_chip(&stage1_stamped, hw.chip_id)?;

    progress!(
        "[4/7] Verified & patched Stage 1 m1n1.macho (execute_window_padded={}) + Stage 2 boot.bin (FDT@0x{:x}, {} DTBs, 0-pad Image.gz@0x{:x})",
        stage1_prepared.is_padded(),
        stage2_insp.fdt_offset,
        stage2_insp.fdt_count,
        stage2_insp.image_gz_offset
    );

    // Step 5: Stream rootfs image to `/dev/rdisk0sN` in 4 MiB aligned chunks (zero e2fsprogs)
    let rootfs_zst = opts
        .rootfs_zst
        .as_deref()
        .context("missing --rootfs <path/to/os-rootfs.img.zst>")?;
    let raw_linux_dev = to_raw_disk_path(linux_disk);
    if opts.dry_run {
        progress!(
            "[5/7] [dry-run] would stream {} -> {} in 4 MiB aligned chunks (online resize in NixOS firstboot)",
            rootfs_zst.display(),
            raw_linux_dev
        );
    } else {
        let _ = Command::new("diskutil")
            .args(["unmount", "force", linux_disk])
            .status();
        progress!(
            "[5/7] Streaming {} -> {} (4 MiB aligned chunks)...",
            rootfs_zst.display(),
            raw_linux_dev
        );
        let pb = ProgressBar::new_spinner();
        pb.set_style(
            ProgressStyle::with_template(
                "{spinner:.green} [{elapsed_precise}] {bytes} ({bytes_per_sec}) {msg}",
            )
            .unwrap(),
        );
        let stats = stream_zstd_to_raw_device(
            rootfs_zst,
            Path::new(&raw_linux_dev),
            expected_rootfs_sha512.as_deref(),
            Some(&pb),
        )?;
        progress!(
            "      Streamed {} bytes ({} chunks, {} bytes written aligned, sha512={}...)",
            stats.bytes_decompressed,
            stats.chunks_written,
            stats.bytes_written,
            &stats.sha512[..16]
        );
    }

    // Step 6: Mount ESP via `diskutil mount` (`fskit`-safe), install boot.bin, firmware, host.json
    let stage1_dest = stub_data_mount.join("m1n1.macho");
    let manifest = InstallManifest {
        schema_version: InstallManifest::SCHEMA_VERSION,
        stub_name: stub_vg.display_name().to_string(),
        stub_vgid: stub_vg.vgid.clone(),
        stub_mount: stub_mount.clone(),
        stub_data_mount: stub_data_mount.clone(),
        stub_macos_version: stub_ver.product_version.clone(),
        stub_macos_build: stub_ver.build_version.clone(),
        esp_disk: esp_disk.to_string(),
        esp_partuuid: esp_partuuid.clone(),
        linux_disk: linux_disk.to_string(),
        linux_partuuid: linux_partuuid.clone(),
        stage1_macho_path: stage1_dest.clone(),
        model_filename: CANONICAL_MODEL_FILENAME.to_string(),
    };

    if opts.dry_run {
        let fw_desc = match discover_firmware_source_for_board(
            &opts.firmware_search_roots,
            Path::new(MACOS_SYSTEM_FIRMWARE_ROOT),
            &hw.spec,
        ) {
            Some(FirmwareSource::Archive(c)) => c.source_path.display().to_string(),
            Some(FirmwareSource::NativeMacOs(p)) => format!(
                "{} (native {}: {} wifi + {} bt -> firmware.tar)",
                p.system_root.display(),
                p.board,
                p.wifi_files.len(),
                p.bt_files.len()
            ),
            None => "none".to_string(),
        };
        progress!(
            "[6/7] [dry-run] would mount {esp_disk} via `diskutil mount`, install boot.bin -> <ESP>/m1n1/boot.bin, stage firmware ({fw_desc}) + install-meta.json -> <ESP>/os-firstboot/",
        );
        progress!(
            "[7/7] [dry-run] would write stamped m1n1.macho -> {}, manifest + Finish OS Install.app -> {} and <ESP>/os-recovery/",
            stage1_dest.display(),
            stub_data_mount.display()
        );
        progress!("Dry-run completed cleanly. Zero disk modifications performed.");
        return Ok(());
    }

    let esp_mount = EspMount::mount(esp_disk)?;
    let esp_root = esp_mount.path();

    // Install patched Stage 2 boot.bin -> <ESP>/m1n1/boot.bin
    let esp_boot_dir = esp_root.join("m1n1");
    std::fs::create_dir_all(&esp_boot_dir)?;
    std::fs::write(esp_boot_dir.join("boot.bin"), &stage2_patched)?;

    // Stage locally extracted Apple firmware + install-meta.json -> <ESP>/os-firstboot/,
    // including the newly created stub's Preboot / Restore Firmware tree so clean factory Macs
    // always find `<Board>_Multitouch.im4p` (M2–M4 trackpad) and Touch Bar firmware (`j293`/`j493`).
    let mut extra_fw_roots = vec![
        stub_mount.join("Restore"),
        stub_data_mount.join("Restore"),
    ];
    if let Some(ref pb) = created_preboot_mount {
        extra_fw_roots.push(pb.clone());
    }
    let staged_fw = stage_local_firmware_for_board_with_roots(
        &opts.firmware_search_roots,
        &extra_fw_roots,
        esp_root,
        &hw.spec,
        false,
    )?;
    // Also collect this Mac's verified speaker protection tuning from Apple's pinned IPSW
    // into <ESP>/os-firstboot/firmware/apple/audio-tuning/ so NixOS boot 1 works offline
    // with zero 60-second speaker-provisioning wait. Non-fatal if offline.
    let esp_fw_dir = esp_root.join("os-firstboot").join("firmware");
    match crate::speaker::collect_speaker_tuning_from_ipsw(&esp_fw_dir, None) {
        Ok(dest) => progress!(
            "      Staged verified IPSW speaker tuning -> {}",
            dest.display()
        ),
        Err(e) => progress!(
            "      Warning: could not pre-stage IPSW speaker tuning ({e}); NixOS will acquire it online after login"
        ),
    }
    let harvested = harvest_macos_settings();
    let host_json = HostJson {
        machine_model: hw.board.clone(),
        macos_version: stub_ver.product_version.clone(),
        macos_build: stub_ver.build_version.clone(),
        esp_partuuid: esp_partuuid.clone(),
        linux_partuuid: linux_partuuid.clone(),
        firmware_archive: staged_fw.as_ref().map(|(label, _)| label.clone()),
        model_filename: CANONICAL_MODEL_FILENAME.to_string(),
        timezone: Some(harvested.timezone),
        locale: Some(harvested.locale),
        language: Some(harvested.language),
        keyboard: Some(harvested.keyboard),
        board_id: Some(hw.board_id_hex()),
        chip_id: Some(hw.chip_id_hex()),
        device_class: Some(hw.device_class.clone()),
        mac_product_name: Some(hw.mac_product_name.clone()),
        default_scale: Some(hw.default_scale),
    };
    host_json.save(&esp_root.join("os-firstboot").join(HostJson::FILENAME))?;

    // Note: Large LLM weights (15-16 GiB GGUFs) are baked into `os-rootfs.img.zst` on full
    // editions and never copied onto the 500 MiB FAT32 ESP (which has a 4 GiB file size limit).
    if let Some(ref wdir) = opts.weights_dir {
        progress!(
            "      Note: skipping ESP copy for --weights-dir {} (bake weights into os-rootfs.img.zst instead)",
            wdir.display()
        );
    }
    progress!(
        "[6/7] Installed Stage 2 boot.bin and staged firstboot artifacts on {}",
        esp_root.display()
    );

    // Step 7: Write stamped (and execute-window-padded on M4) Stage 1 m1n1.macho, manifest,
    // and Finish OS Install.app onto `<Stub>` (System, sibling of Finish OS Install.app so .app
    // signature stays sealed), writable `<Stub> - Data/`, and `<ESP>/os-recovery/`.
    stage1_prepared.write_to(&stage1_dest)?;
    manifest.save(&stub_data_mount.join(InstallManifest::FILENAME))?;

    // Ensure <System> is writable, stage sibling m1n1.macho + manifest + Finish OS Install.app,
    // and flip `.IAPhysicalMedia` + `SystemVersion-disabled.plist` for 1TR auto-launch.
    let _ = Command::new("/sbin/mount")
        .args(["-u", "-w", &stub_mount.to_string_lossy()])
        .status();
    let _ = stage1_prepared.write_to(&stub_mount.join("m1n1.macho"));
    let _ = manifest.save(&stub_mount.join(InstallManifest::FILENAME));

    let esp_recovery_dir = esp_root.join("os-recovery");
    std::fs::create_dir_all(&esp_recovery_dir)?;
    manifest.save(&esp_recovery_dir.join(InstallManifest::FILENAME))?;

    if let Some(ref app_src) = opts.recovery_app {
        let sys_app = stub_mount.join("Finish OS Install.app");
        let _ = std::fs::remove_dir_all(&sys_app);
        copy_dir_recursive(app_src, &sys_app)?;
        let data_app = stub_data_mount.join("Finish OS Install.app");
        let _ = std::fs::remove_dir_all(&data_app);
        copy_dir_recursive(app_src, &data_app)?;
        let esp_app = esp_recovery_dir.join("Finish OS Install.app");
        let _ = std::fs::remove_dir_all(&esp_app);
        copy_dir_recursive(app_src, &esp_app)?;
    }

    // Pair the newly created stub via `bless --setBoot --device /dev/<sys_disk>` when
    // credentials were supplied, then flip to 1TR auto-launch mode (`.IAPhysicalMedia`).
    let paired_via_bless = if let (Some(ref user), Some(ref pass_file)) =
        (&opts.bless_user, &opts.bless_pass_file)
    {
        let pass_raw = std::fs::read_to_string(pass_file)
            .with_context(|| format!("failed reading bless password file {}", pass_file.display()));
        let _ = std::fs::remove_file(pass_file);
        let password = pass_raw?.trim_end_matches(['\r', '\n']).to_string();
        let sys_disk = stub_vg
            .system_member()
            .map(|m| m.disk.as_str())
            .context("stub Volume Group missing System member for bless --setBoot")?;
        progress!(
            "[7/7] Pairing NixOS stub ({sys_disk}) via bless --setBoot for 1TR auto-launch..."
        );
        activate_1tr_handoff(
            &stub_mount,
            sys_disk,
            &EnrollCredentials {
                username: user.clone(),
                password,
            },
        )
        .context("failed pairing NixOS stub via bless --setBoot")?;
        true
    } else {
        false
    };

    if !paired_via_bless {
        // Fallback when --bless-user/--bless-pass-file are not supplied (CLI mode):
        // activate 1TR auto-launch markers if IAPhysicalMedia-disabled.plist is present.
        let ia_disabled = stub_mount.join("IAPhysicalMedia-disabled.plist");
        let ia_active = stub_mount.join(".IAPhysicalMedia");
        let sysver_active = stub_mount.join("System/Library/CoreServices/SystemVersion.plist");
        let sysver_disabled =
            stub_mount.join("System/Library/CoreServices/SystemVersion-disabled.plist");
        if ia_disabled.is_file() {
            if sysver_active.is_file() {
                std::fs::rename(&sysver_active, &sysver_disabled)?;
            }
            std::fs::rename(&ia_disabled, &ia_active)?;
        }
    }

    esp_mount.unmount()?;
    progress!("[7/7] Installed Stage 1 m1n1.macho, manifest, and Finish OS Install.app");
    progress!("\nNext steps:");
    progress!("  1. Shut down this Mac.");
    progress!("  2. Press and hold the power button until 'Loading startup options' appears (1TR).");
    progress!("  3. Open 'Finish OS Install.app' from '{}' (or <ESP>/os-recovery) to enroll the bootloader and reboot.", stub_data_mount.display());
    Ok(())
}

fn resolve_stub_mounts(vg: &VolumeGroup) -> Result<(PathBuf, PathBuf)> {
    let sys_disk = vg
        .system_member()
        .map(|m| m.disk.as_str())
        .context("stub Volume Group missing System member")?;
    let data_disk = vg
        .data_member()
        .map(|m| m.disk.as_str())
        .context("stub Volume Group missing Data member")?;

    let sys_info = read_diskutil_info(sys_disk)?;
    let data_info = read_diskutil_info(data_disk)?;

    let sys_mount = sys_info.mount_point.unwrap_or_else(|| {
        PathBuf::from(format!("/Volumes/{}", vg.display_name()))
    });
    let data_mount = data_info.mount_point.unwrap_or_else(|| {
        PathBuf::from(format!("/Volumes/{} - Data", vg.display_name()))
    });

    Ok((sys_mount, data_mount))
}

fn create_macos_stub_with_startosinstall(installer_app: &Path, stub_name: &str) -> Result<()> {
    let bin = installer_app.join("Contents/Resources/startosinstall");
    if !bin.is_file() {
        bail!("startosinstall not found at {}", bin.display());
    }
    let vol_path = format!("/Volumes/{stub_name}");
    let status = Command::new(&bin)
        .args(["--agreetolicense", "--volume", &vol_path])
        .status()
        .with_context(|| format!("failed running {}", bin.display()))?;
    if !status.success() {
        bail!("startosinstall exited with {status}");
    }
    Ok(())
}

/// Creates the 500 MiB FAT32 ESP and Linux Filesystem partition in the contiguous free
/// region using SIP-safe `diskutil addPartition` + `newfs_msdos -F 32` (preserving the
/// EFI System Partition GPT type GUID `C12A7328-F81F-11D2-BA4B-00A0C93EC93B`), and returns
/// `(esp_disk, linux_disk)` (e.g. `("disk0s3", "disk0s4")`).
fn create_esp_and_linux_partitions(
    disk: &str,
    entries_before: &[os_core::gpt::GptEntry],
    free_start: u64,
    free_size: u64,
    sector_size: u64,
) -> Result<(String, String)> {
    let esp_sectors = ESP_SIZE_BYTES / sector_size;
    if free_size <= esp_sectors {
        bail!("free gap too small for 500 MiB ESP + Linux partition");
    }
    let free_end = free_start + free_size;

    // Find the partition immediately preceding the free gap (e.g. disk0s5 after stub creation)
    // and resolve its LIVE BSD slice identifier by byte offset (never assume GPT index == BSD slice!).
    let prev_entry = entries_before
        .iter()
        .filter(|e| e.index.is_some() && e.start + e.size <= free_start)
        .max_by_key(|e| e.start + e.size)
        .with_context(|| format!("could not locate partition preceding free gap at {free_start}"))?;
    let prev_slice =
        resolve_live_slice_by_offset(disk, prev_entry.start.saturating_mul(sector_size))?;

    // 1. Create 500 MiB EFI System Partition (SIP-safe `diskutil addPartition`)
    let efi_type_arg = format!("%{EFI_TYPE_GUID}%");
    let status = Command::new("diskutil")
        .args(["addPartition", &prev_slice, &efi_type_arg, "%noformat%", "500m"])
        .status()?;
    if !status.success() {
        bail!("`diskutil addPartition {prev_slice} {efi_type_arg} %noformat% 500m` failed with {status}");
    }

    // Re-read GPT and resolve exact newly created live BSD ESP slice by byte offset
    let after_esp = read_gpt(disk)
        .with_context(|| format!("failed re-reading GPT on {disk} after creating ESP"))?;
    let esp_entry = after_esp
        .iter()
        .find(|e| {
            e.index.is_some()
                && e.start >= free_start
                && e.start < free_end
                && e.contents.to_ascii_uppercase().contains(EFI_TYPE_GUID)
        })
        .with_context(|| format!("could not find newly created ESP in gap {free_start}..{free_end}"))?;
    let esp_disk =
        resolve_live_slice_by_offset(disk, esp_entry.start.saturating_mul(sector_size))?;

    // 2. Format the newly created ESP as FAT32 via `newfs_msdos` so its EFI GPT type GUID
    //    (`C12A7328-...`) is preserved (unlike `diskutil eraseVolume MS-DOS`, which changes
    //    the GPT type to Microsoft Basic Data).
    let _ = Command::new("diskutil")
        .args(["unmount", "force", &esp_disk])
        .status();
    let raw_esp = to_raw_disk_path(&esp_disk);
    let fmt_status = Command::new("newfs_msdos")
        .args(["-F", "32", "-v", "EFI", &raw_esp])
        .status()?;
    if !fmt_status.success() {
        bail!("`newfs_msdos -F 32 -v EFI {raw_esp}` failed with {fmt_status}");
    }

    // 3. Create Linux Filesystem partition filling all remaining contiguous free space (`0` = fit-to-fill)
    let linux_type_arg = format!("%{LINUX_FS_TYPE_GUID}%");
    let status = Command::new("diskutil")
        .args(["addPartition", &esp_disk, &linux_type_arg, "%noformat%", "0"])
        .status()?;
    if !status.success() {
        bail!("`diskutil addPartition {esp_disk} {linux_type_arg} %noformat% 0` failed with {status}");
    }

    // Re-read GPT and resolve exact newly created live BSD Linux slice by byte offset
    let after_linux = read_gpt(disk)
        .with_context(|| format!("failed re-reading GPT on {disk} after creating Linux partition"))?;
    let linux_entry = after_linux
        .iter()
        .find(|e| {
            e.index.is_some()
                && e.start >= free_start
                && e.start < free_end
                && e.contents.to_ascii_uppercase().contains(LINUX_FS_TYPE_GUID)
        })
        .with_context(|| format!("could not find newly created Linux partition in gap {free_start}..{free_end}"))?;
    let linux_disk =
        resolve_live_slice_by_offset(disk, linux_entry.start.saturating_mul(sector_size))?;

    Ok((esp_disk, linux_disk))
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> Result<()> {
    if !src.is_dir() {
        bail!("expected directory at {}", src.display());
    }
    std::fs::create_dir_all(dst)?;
    for entry in std::fs::read_dir(src)? {
        let entry = entry?;
        let ty = entry.file_type()?;
        let target = dst.join(entry.file_name());
        if ty.is_dir() {
            copy_dir_recursive(&entry.path(), &target)?;
        } else {
            std::fs::copy(entry.path(), &target)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn run_inspect_succeeds_for_m1_and_m4_boards_without_diskutil_and_rejects_bad_inputs() {
        for board in ["j293", "j314s", "j316c", "j616c"] {
            run_inspect("disk0", &[], Some(board), None, None, false)
                .unwrap_or_else(|e| panic!("run_inspect --board {board} failed: {e}"));
        }

        // Unsupported board fails closed
        assert!(run_inspect("disk0", &[], Some("macmini99"), None, None, false).is_err());

        // Missing or unsigned bundle_dir fails closed
        let missing_bundle = std::env::temp_dir().join("os-install-nonexistent-bundle-test");
        assert!(
            run_inspect("disk0", &[], Some("j293"), Some(&missing_bundle), None, false).is_err()
        );
    }

    #[test]
    fn ensure_host_macos_supported_enforces_27_2_without_backwards_compat() {
        let tmp =
            std::env::temp_dir().join(format!("os-install-host-macos27-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let cs_dir = tmp.join("System/Library/CoreServices");
        std::fs::create_dir_all(&cs_dir).unwrap();

        for valid_ver in ["27.2", "27.2.1", "27.3"] {
            std::fs::write(
                cs_dir.join("SystemVersion.plist"),
                format!(
                    r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>26B131</string>
  <key>ProductVersion</key><string>{valid_ver}</string>
</dict></plist>"#
                ),
            )
            .unwrap();
            let v = ensure_host_macos_supported(&tmp).unwrap();
            assert!(v.is_at_least(27, 2));
        }

        for old_ver in ["27.1.9", "26.7.1", "26.5", "15.6", "14.0"] {
            std::fs::write(
                cs_dir.join("SystemVersion.plist"),
                format!(
                    r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>OLD</string>
  <key>ProductVersion</key><string>{old_ver}</string>
</dict></plist>"#
                ),
            )
            .unwrap();
            assert!(
                ensure_host_macos_supported(&tmp).is_err(),
                "host macOS {old_ver} must be rejected"
            );
        }

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
