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
    resolve_stub_volume_group, verify_stub_mount_version, VolumeGroup,
};
use os_core::enroll::EnrollCredentials;
use os_core::esp::EspMount;
use os_core::gpt::{
    read_diskutil_info, read_gpt, resolve_live_slice_by_offset, verify_free_space_after_apfs,
    DEFAULT_SECTOR_SIZE, EFI_TYPE_GUID, LINUX_FS_TYPE_GUID, MIN_INSTALL_FREE_BYTES,
};
use os_core::manifest::{
    required_free_bytes_for_bundle, required_partition_free_bytes_for_bundle, HostJson,
    InstallManifest, CANONICAL_MODEL_FILENAME,
};
use os_core::patch::{patch_stage2_boot_bin, stamp_stage1_m1n1, verify_stage2_boot_bin};
use os_core::settings::harvest_macos_settings;
use os_core::stub::{
    activate_1tr_handoff, create_minimal_26b131_stub, StubCreateOptions, STUB_NAME_DEFAULT,
};
use os_core::verify::verify_bundle_manifest_except;

use crate::firmware::{
    discover_firmware_source, stage_local_firmware, FirmwareSource, MACOS_SYSTEM_FIRMWARE_ROOT,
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

/// Read-only inspection of disk0 GPT, APFS Volume Groups, host macOS version, and firmware.
pub fn run_inspect(disk: &str, firmware_roots: &[PathBuf]) -> Result<()> {
    println!("=== J616c OS Installer — System Inspection (read-only) ===");

    // 1. Host macOS version
    match verify_stub_mount_version(Path::new("/")) {
        Ok(ver) => println!(
            "Host macOS: {} ({}) [OK >= 27.2]",
            ver.product_version, ver.build_version
        ),
        Err(e) => println!("Host macOS: WARNING — {e}"),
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
            match verify_free_space_after_apfs(&entries, sector_size, MIN_INSTALL_FREE_BYTES) {
                Ok(free) => println!(
                    "Contiguous free space after APFS: {:.2} GiB [OK >= 40 GiB]",
                    free.size_gib(sector_size)
                ),
                Err(e) => println!("Contiguous free space after APFS: {e}"),
            }
        }
        Err(e) => {
            println!("GPT table: could not read `gpt -r show {disk}` ({e}) — run with sudo for raw GPT inspection.");
        }
    }

    // 3. APFS Volume Groups
    let groups = list_volume_groups()?;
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

    // 4. Local firmware discovery (Priority 1: vendorfw/firmware.tar, 2: asahi/all_firmware.tar.gz, 3: native /usr/share/firmware)
    match discover_firmware_source(firmware_roots, Path::new(MACOS_SYSTEM_FIRMWARE_ROOT)) {
        Some(FirmwareSource::Archive(fw)) => println!(
            "Local firmware: {} (preferred vendorfw={})",
            fw.source_path.display(),
            fw.is_vendorfw
        ),
        Some(FirmwareSource::NativeMacOs(plan)) => println!(
            "Local firmware: {} (native extraction: {} wifi + {} bt files, {} SKU symlinks)",
            plan.system_root.display(),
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

/// Runs the full installation or `--dry-run` validation pipeline.
pub fn run_install(opts: &InstallOptions) -> Result<()> {
    let mode = if opts.dry_run { "DRY-RUN" } else { "INSTALL" };
    progress!("=== J616c OS Installer ({mode}) ===");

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
    let stage2_insp = verify_stage2_boot_bin(&stage2_patched)?;

    let stage1_path = opts
        .stage1_macho
        .as_deref()
        .context("missing --stage1-macho <path/to/m1n1.macho>")?;
    let stage1_raw = std::fs::read(stage1_path)
        .with_context(|| format!("failed reading Stage 1 {}", stage1_path.display()))?;
    let stage1_stamped = stamp_stage1_m1n1(&stage1_raw, &esp_partuuid)?;

    progress!(
        "[4/7] Verified & patched Stage 1 m1n1.macho + Stage 2 boot.bin (FDT@0x{:x}, 0-pad Image.gz@0x{:x})",
        stage2_insp.fdt_offset, stage2_insp.image_gz_offset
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
        let fw_desc = match discover_firmware_source(
            &opts.firmware_search_roots,
            Path::new(MACOS_SYSTEM_FIRMWARE_ROOT),
        ) {
            Some(FirmwareSource::Archive(c)) => c.source_path.display().to_string(),
            Some(FirmwareSource::NativeMacOs(p)) => format!(
                "{} (native: {} wifi + {} bt -> firmware.tar)",
                p.system_root.display(),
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

    // Stage locally extracted Apple firmware + install-meta.json -> <ESP>/os-firstboot/
    let staged_fw = stage_local_firmware(&opts.firmware_search_roots, esp_root, false)?;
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
        machine_model: "j616c".to_string(),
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

    // Step 7: Write stamped Stage 1 m1n1.macho, manifest, and Finish OS Install.app
    // onto `<Stub>` (System, sibling of Finish OS Install.app so .app signature stays sealed),
    // writable `<Stub> - Data/`, and `<ESP>/os-recovery/`.
    std::fs::write(&stage1_dest, &stage1_stamped)?;
    manifest.save(&stub_data_mount.join(InstallManifest::FILENAME))?;

    // Ensure <System> is writable, stage sibling m1n1.macho + manifest + Finish OS Install.app,
    // and flip `.IAPhysicalMedia` + `SystemVersion-disabled.plist` for 1TR auto-launch.
    let _ = Command::new("/sbin/mount")
        .args(["-u", "-w", &stub_mount.to_string_lossy()])
        .status();
    let _ = std::fs::write(stub_mount.join("m1n1.macho"), &stage1_stamped);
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
