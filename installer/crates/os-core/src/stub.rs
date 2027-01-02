use std::ffi::CString;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use plist::Value;

use crate::apfs::{find_macintosh_hd_vgid, list_volume_groups};
use crate::enroll::EnrollCredentials;
use crate::error::{CoreError, Result};
use crate::gpt::read_diskutil_info;
use crate::hardware::detect_mac_hardware;
use crate::ipsw::{
    decrypt_aea1_basesystem, select_target_identity, CurlRangeReader, MacIdentityQuery, RemoteZip,
    IPSW_26B131_URL,
};

/// macOS 26/27 APFS stub container size (`5_999_951_872` bytes ≈ 6.0 GB, per spec §2.1).
pub const STUB_CONTAINER_BYTES: u64 = 5_999_951_872;

/// Default stub Volume Group display name.
pub const STUB_NAME_DEFAULT: &str = "NixOS";

/// Darwin APFS `APFSIOC_VOL_BOOTABLE = _IOWR('J', 'W', i32)`.
pub const APFSIOC_VOL_BOOTABLE: libc::c_ulong = 0xc004_4a57;

/// FinderInfo xattr value setting `kHasCustomIcon = 0x0400` so Startup Options renders `.VolumeIcon.icns`.
pub const FINDER_INFO_CUSTOM_ICON_HEX: &str =
    "0000000000000000040000000000000000000000000000000000000000000000";

/// `.IAPhysicalMedia` plist used to auto-launch `Finish OS Install.app` in 1TR Recovery.
pub const IA_PHYSICAL_MEDIA_PLIST: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>AppName</key>
    <string>Finish OS Install.app</string>
    <key>ProductBuildVersion</key>
    <string>00A191</string>
    <key>ProductVersion</key>
    <string>12.1</string>
</dict>
</plist>
"#;

#[derive(Debug, Clone)]
pub struct CreatedStub {
    pub name: String,
    pub vgid: String,
    pub container_disk: String,
    pub physical_slice: String,
    pub system_disk: String,
    pub data_disk: String,
    pub preboot_disk: String,
    pub recovery_disk: String,
    pub system_mount: PathBuf,
    pub data_mount: PathBuf,
    pub preboot_mount: PathBuf,
    pub recovery_mount: PathBuf,
}

#[derive(Debug, Clone)]
pub struct StubCreateOptions {
    /// Partition immediately preceding the contiguous free space (e.g. `"disk0s2"`).
    pub prev_slice: String,
    /// Display name for the stub volume (default `"NixOS"`).
    pub stub_name: String,
    /// IPSW URL (default `IPSW_26B131_URL`).
    pub ipsw_url: String,
    /// Optional path to NixOS snowflake `.icns` file for `<System>/.VolumeIcon.icns`.
    pub volume_icon_icns: Option<PathBuf>,
    /// Optional path to `Finish OS Install.app` to stage onto `<System>/Finish OS Install.app`.
    pub recovery_app: Option<PathBuf>,
    /// Target Mac hardware identity for `BuildManifest.plist` matching (auto-detected if `None`).
    pub identity: Option<MacIdentityQuery>,
}

impl Default for StubCreateOptions {
    fn default() -> Self {
        Self {
            prev_slice: "disk0s2".to_string(),
            stub_name: STUB_NAME_DEFAULT.to_string(),
            ipsw_url: IPSW_26B131_URL.to_string(),
            volume_icon_icns: None,
            recovery_app: None,
            identity: None,
        }
    }
}

/// Validates initial APFS volume roles inside a freshly created container.
/// macOS 27.2 may auto-create `Update`/`VM`/`Preboot`/`Recovery` alongside the initial unroled volume.
pub fn is_allowed_initial_apfs_role(roles: &[String]) -> bool {
    if roles.is_empty() {
        return true;
    }
    roles
        .iter()
        .all(|r| matches!(r.as_str(), "Preboot" | "Recovery" | "VM" | "Update"))
}

/// Creates a minimal macOS 27.2.1 (`26B131`) APFS stub (`~6.0 GB`) in the contiguous free
/// space after `opts.prev_slice`, streams the minimal ~1.30 GB stub files from Apple's
/// official IPSW via HTTP `Range`, installs `.VolumeIcon.icns` + `APFSIOC_VOL_BOOTABLE`,
/// copies `AdminUserRecoveryInfo.plist`, and stages `Finish OS Install.app` +
/// `IAPhysicalMedia-disabled.plist`.
pub fn create_minimal_26b131_stub<F>(opts: &StubCreateOptions, mut on_step: F) -> Result<CreatedStub>
where
    F: FnMut(&str),
{
    if opts
        .stub_name
        .trim()
        .to_ascii_lowercase()
        .starts_with("macintosh hd")
    {
        return Err(CoreError::ProtectedVolumeGroup {
            vgid: "<new>".into(),
            name: opts.stub_name.clone(),
        });
    }

    on_step(&format!(
        "Creating 6.0 GB APFS stub container `{}` after {}...",
        opts.stub_name, opts.prev_slice
    ));
    let before_containers = snapshot_apfs_containers()?;

    run_diskutil(&[
        "addPartition",
        &opts.prev_slice,
        "apfs",
        &opts.stub_name,
        &STUB_CONTAINER_BYTES.to_string(),
    ])?;

    let after_containers = snapshot_apfs_containers()?;
    let new_container = after_containers
        .into_iter()
        .find(|c| !before_containers.iter().any(|b| b.disk == c.disk))
        .ok_or_else(|| {
            CoreError::Apfs("could not locate newly created APFS container after addPartition".into())
        })?;

    // Validate macOS 27.2 initial roles
    for vol in &new_container.volumes {
        if !is_allowed_initial_apfs_role(&vol.roles) {
            return Err(CoreError::Apfs(format!(
                "unexpected initial APFS volume role {:?} on {}",
                vol.roles, vol.disk
            )));
        }
    }

    let init_vol = new_container
        .volumes
        .iter()
        .find(|v| v.roles.is_empty())
        .ok_or_else(|| {
            CoreError::Apfs(format!(
                "new container {} missing initial unroled volume",
                new_container.disk
            ))
        })?
        .disk
        .clone();

    let data_name = format!("{} - Data", opts.stub_name);
    on_step(&format!(
        "Configuring APFS Volume Group `{}` (Data/System/Preboot/Recovery)...",
        opts.stub_name
    ));
    run_diskutil(&["apfs", "changeVolumeRole", &init_vol, "D"])?;
    run_diskutil(&["rename", &init_vol, &data_name])?;
    run_diskutil(&[
        "apfs",
        "addVolume",
        &new_container.disk,
        "apfs",
        &opts.stub_name,
        "-role",
        "S",
        "-groupWith",
        &init_vol,
    ])?;

    let cur_vols = snapshot_container_volumes(&new_container.disk)?;
    if !cur_vols.iter().any(|v| v.roles.iter().any(|r| r == "Preboot")) {
        run_diskutil(&[
            "apfs",
            "addVolume",
            &new_container.disk,
            "apfs",
            "Preboot",
            "-role",
            "B",
        ])?;
    }
    if !cur_vols.iter().any(|v| v.roles.iter().any(|r| r == "Recovery")) {
        run_diskutil(&[
            "apfs",
            "addVolume",
            &new_container.disk,
            "apfs",
            "Recovery",
            "-role",
            "R",
        ])?;
    }

    let final_vols = snapshot_container_volumes(&new_container.disk)?;
    let sys_disk = find_role_disk(&final_vols, "System")?;
    let data_disk = find_role_disk(&final_vols, "Data")?;
    let preboot_disk = find_role_disk(&final_vols, "Preboot")?;
    let recovery_disk = find_role_disk(&final_vols, "Recovery")?;

    let sys_mount = ensure_mounted(&sys_disk)?;
    let data_mount = ensure_mounted(&data_disk)?;
    let preboot_mount = ensure_mounted(&preboot_disk)?;
    let recovery_mount = ensure_mounted(&recovery_disk)?;

    // Resolve VGID of newly created stub
    let groups = list_volume_groups()?;
    let vgid = groups
        .iter()
        .find(|g| g.container_disk == new_container.disk)
        .map(|g| g.vgid.clone())
        .ok_or_else(|| {
            CoreError::Apfs(format!(
                "could not resolve VGID for newly created container {}",
                new_container.disk
            ))
        })?;

    let query = match opts.identity {
        Some(ref q) => q.clone(),
        None => detect_mac_hardware()?.identity_query(),
    };

    on_step("Opening official macOS 27.2.1 (26B131) IPSW via HTTP Range...");
    let reader = CurlRangeReader::open(&opts.ipsw_url)?;
    let rzip = RemoteZip::open(reader)?;

    on_step(&format!("Matching {} BuildManifest.plist...", query.device_class));
    let raw_manifest = rzip.extract_bytes("BuildManifest.plist")?;
    let matched = select_target_identity(&raw_manifest, &query)?;

    // 1. System volume files
    on_step("Populating NixOS System volume...");
    let bootcaches = rzip.extract_bytes("usr/standalone/bootcaches.plist")?;
    let platform_support = rzip.extract_bytes("PlatformSupport.plist")?;
    let sysver_raw = rzip.extract_bytes("SystemVersion.plist")?;
    let restorever_raw = rzip.extract_bytes("RestoreVersion.plist")?;

    write_file_creating_dirs(&sys_mount.join("usr/standalone/bootcaches.plist"), &bootcaches)?;
    write_file_creating_dirs(
        &sys_mount.join("System/Library/CoreServices/PlatformSupport.plist"),
        &platform_support,
    )?;

    let stub_sysver = patch_system_version_for_stub(&sysver_raw)?;
    write_file_creating_dirs(
        &sys_mount.join("System/Library/CoreServices/SystemVersion.plist"),
        &stub_sysver,
    )?;

    // NixOS snowflake `.VolumeIcon.icns` + FinderInfo custom icon flag
    if let Some(ref icns) = opts.volume_icon_icns {
        if icns.is_file() {
            std::fs::copy(icns, sys_mount.join(".VolumeIcon.icns"))?;
            let _ = Command::new("xattr")
                .args([
                    "-wx",
                    "com.apple.FinderInfo",
                    FINDER_INFO_CUSTOM_ICON_HEX,
                    &sys_mount.to_string_lossy(),
                ])
                .status();
        }
    }

    // Mark APFS System volume bootable via Darwin fsctl(APFSIOC_VOL_BOOTABLE)
    set_apfs_volume_bootable(&sys_mount)?;

    // Symlink <System>/Restore -> <Preboot>/<VGID>/Restore
    let restore_dir = preboot_mount.join(&vgid).join("Restore");
    std::fs::create_dir_all(&restore_dir)?;
    let sys_restore_link = sys_mount.join("Restore");
    if !sys_restore_link.exists() {
        let _ = std::os::unix::fs::symlink(&restore_dir, &sys_restore_link);
    }

    // Stage IAPhysicalMedia-disabled.plist + Finish OS Install.app on <System>
    std::fs::write(
        sys_mount.join("IAPhysicalMedia-disabled.plist"),
        IA_PHYSICAL_MEDIA_PLIST,
    )?;
    if let Some(ref app_src) = opts.recovery_app {
        if app_src.is_dir() {
            copy_dir_all(app_src, &sys_mount.join("Finish OS Install.app"))?;
        }
    }

    // 2. Data volume skeleton
    std::fs::create_dir_all(data_mount.join("private/var/db/dslocal"))?;

    // 3. Preboot/<VGID>/Restore bundle
    on_step(&format!(
        "Streaming {} {} firmware components via HTTP Range...",
        matched.component_paths.len(),
        query.device_class
    ));
    write_file_creating_dirs(
        &restore_dir.join("BuildManifest.plist"),
        &matched.pruned_manifest_xml,
    )?;
    write_file_creating_dirs(&restore_dir.join("SystemVersion.plist"), &sysver_raw)?;
    write_file_creating_dirs(&restore_dir.join("RestoreVersion.plist"), &restorever_raw)?;
    write_file_creating_dirs(
        &restore_dir.join("usr/standalone/bootcaches.plist"),
        &bootcaches,
    )?;

    // BootabilityBundle files
    for name in rzip.entry_names_with_prefix("BootabilityBundle/Restore/Bootability/") {
        if let Some(rel) = name.strip_prefix("BootabilityBundle/Restore/") {
            let bytes = rzip.extract_bytes(&name)?;
            write_file_creating_dirs(&restore_dir.join(rel), &bytes)?;
        }
    }
    if rzip
        .entry("BootabilityBundle/Restore/Firmware/Bootability.dmg.trustcache")
        .is_some()
    {
        let tc = rzip.extract_bytes("BootabilityBundle/Restore/Firmware/Bootability.dmg.trustcache")?;
        write_file_creating_dirs(&restore_dir.join("Bootability/Bootability.trustcache"), &tc)?;
    }

    // Firmware/Manifests/restore/macOS Customer/
    for name in rzip.entry_names_with_prefix("Firmware/Manifests/restore/macOS Customer/") {
        if let Some(rel) = name.strip_prefix("Firmware/Manifests/restore/macOS Customer/") {
            let bytes = rzip.extract_bytes(&name)?;
            write_file_creating_dirs(&restore_dir.join(rel), &bytes)?;
        }
    }

    // Unique target manifest components
    for path in &matched.component_paths {
        let bytes = rzip.extract_bytes(path)?;
        write_file_creating_dirs(&restore_dir.join(path), &bytes)?;
    }

    // Copy AdminUserRecoveryInfo.plist from running macOS Preboot + chflags schg
    copy_admin_user_recovery_info(&preboot_mount, &vgid)?;

    // 4. Recovery/<VGID>/usr/standalone/firmware/arm64eBaseSystem.dmg (stream + HPKE AEA1 decrypt + ditto --hfsCompression)
    on_step(&format!(
        "Streaming & decrypting {} (~1.22 GiB) into Recovery...",
        matched.base_system_path
    ));
    let tmp_dir = std::env::temp_dir().join(format!("os-stub-{}", std::process::id()));
    std::fs::create_dir_all(&tmp_dir)?;
    let aea_tmp = tmp_dir.join("basesystem.dmg.aea");
    let dmg_tmp = tmp_dir.join("basesystem.dmg");

    let stream_res = (|| -> Result<()> {
        rzip.stream_store_entry_to_file(&matched.base_system_path, &aea_tmp)?;
        decrypt_aea1_basesystem(&aea_tmp, &dmg_tmp)?;
        let recovery_dst = recovery_mount
            .join(&vgid)
            .join("usr/standalone/firmware/arm64eBaseSystem.dmg");
        if let Some(parent) = recovery_dst.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let status = Command::new("ditto")
            .args([
                "--hfsCompression",
                &dmg_tmp.to_string_lossy(),
                &recovery_dst.to_string_lossy(),
            ])
            .status()?;
        if !status.success() {
            return Err(CoreError::CommandFailed {
                cmd: format!("ditto --hfsCompression {} {}", dmg_tmp.display(), recovery_dst.display()),
                status: status.code(),
                stderr: "ditto failed".into(),
            });
        }
        Ok(())
    })();

    // Always clean up temp files immediately
    let _ = std::fs::remove_dir_all(&tmp_dir);
    stream_res?;

    Ok(CreatedStub {
        name: opts.stub_name.clone(),
        vgid,
        container_disk: new_container.disk,
        physical_slice: new_container.physical_store,
        system_disk: sys_disk,
        data_disk,
        preboot_disk,
        recovery_disk,
        system_mount: sys_mount,
        data_mount,
        preboot_mount,
        recovery_mount,
    })
}

/// Runs `bless --setBoot --device /dev/<sys_disk> --user <u> --stdinpass` while `SystemVersion.plist`
/// is active, then immediately flips `SystemVersion.plist` -> `SystemVersion-disabled.plist` and
/// `IAPhysicalMedia-disabled.plist` -> `.IAPhysicalMedia` so 1TR auto-launches `Finish OS Install.app`.
pub fn activate_1tr_handoff(
    system_mount: &Path,
    sys_disk: &str,
    creds: &EnrollCredentials,
) -> Result<()> {
    let sysver_active = system_mount.join("System/Library/CoreServices/SystemVersion.plist");
    let sysver_disabled =
        system_mount.join("System/Library/CoreServices/SystemVersion-disabled.plist");
    let ia_disabled = system_mount.join("IAPhysicalMedia-disabled.plist");
    let ia_active = system_mount.join(".IAPhysicalMedia");

    if !sysver_active.is_file() && sysver_disabled.is_file() {
        std::fs::rename(&sysver_disabled, &sysver_active)?;
    }
    if ia_active.is_file() && !ia_disabled.is_file() {
        std::fs::rename(&ia_active, &ia_disabled)?;
    }

    let dev_path = if sys_disk.starts_with("/dev/") {
        sys_disk.to_string()
    } else {
        format!("/dev/{sys_disk}")
    };

    let mut child = Command::new("/usr/sbin/bless")
        .args([
            "--setBoot",
            "--device",
            &dev_path,
            "--user",
            creds.username.trim(),
            "--stdinpass",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;

    if let Some(mut stdin) = child.stdin.take() {
        stdin.write_all(format!("{}\n", creds.password).as_bytes())?;
    }
    let output = child.wait_with_output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("/usr/sbin/bless --setBoot --device {dev_path} --user {} --stdinpass", creds.username.trim()),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }

    // Flip to 1TR auto-launch mode immediately after bless succeeds
    if sysver_active.is_file() {
        std::fs::rename(&sysver_active, &sysver_disabled)?;
    }
    if ia_disabled.is_file() {
        std::fs::rename(&ia_disabled, &ia_active)?;
    }

    Ok(())
}

/// Post-enrollment cleanup inside 1TR (spec §4.3): flips `.IAPhysicalMedia` back to
/// `IAPhysicalMedia-disabled.plist` and `SystemVersion-disabled.plist` back to
/// `SystemVersion.plist` so the next boot enters the enrolled `m1n1.macho` instead of 1TR!
pub fn restore_post_enroll_markers(system_mount: &Path) -> Result<()> {
    let ia_active = system_mount.join(".IAPhysicalMedia");
    let ia_disabled = system_mount.join("IAPhysicalMedia-disabled.plist");
    let sysver_disabled =
        system_mount.join("System/Library/CoreServices/SystemVersion-disabled.plist");
    let sysver_active = system_mount.join("System/Library/CoreServices/SystemVersion.plist");

    if !ia_active.is_file() && !sysver_disabled.is_file() {
        return Ok(());
    }

    // Ensure stub System volume is writable in 1TR
    let _ = Command::new("/sbin/mount")
        .args(["-u", "-w", &system_mount.to_string_lossy()])
        .status();

    if ia_active.is_file() {
        std::fs::rename(&ia_active, &ia_disabled)?;
    }
    if sysver_disabled.is_file() {
        std::fs::rename(&sysver_disabled, &sysver_active)?;
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn set_apfs_volume_bootable(system_mount: &Path) -> Result<()> {
    extern "C" {
        fn fsctl(
            path: *const libc::c_char,
            request: libc::c_ulong,
            data: *mut libc::c_void,
            options: libc::c_uint,
        ) -> libc::c_int;
    }
    let c_path = CString::new(system_mount.to_string_lossy().as_bytes())
        .map_err(|_| CoreError::Apfs("system mount path contains NUL".into()))?;
    let mut enable: i32 = 1;
    let rc = unsafe {
        fsctl(
            c_path.as_ptr(),
            APFSIOC_VOL_BOOTABLE,
            &mut enable as *mut i32 as *mut libc::c_void,
            0,
        )
    };
    if rc != 0 {
        return Err(CoreError::Io(std::io::Error::last_os_error()));
    }
    Ok(())
}

#[cfg(not(target_os = "macos"))]
fn set_apfs_volume_bootable(_system_mount: &Path) -> Result<()> {
    let _ = CString::new("noop");
    Ok(())
}

fn patch_system_version_for_stub(raw_plist: &[u8]) -> Result<Vec<u8>> {
    let mut val = Value::from_reader(std::io::Cursor::new(raw_plist))
        .map_err(|e| CoreError::Manifest(format!("failed parsing SystemVersion.plist: {e}")))?;
    if let Some(dict) = val.as_dictionary_mut() {
        let ver = dict
            .get("ProductVersion")
            .and_then(|v| v.as_string())
            .unwrap_or("27.2.1")
            .to_string();
        dict.insert(
            "ProductUserVisibleVersion".to_string(),
            Value::String(format!("{ver} (stub)")),
        );
    }
    let mut out = Vec::new();
    val.to_writer_xml(&mut out)
        .map_err(|e| CoreError::Manifest(format!("failed serializing SystemVersion.plist: {e}")))?;
    Ok(out)
}

fn copy_admin_user_recovery_info(target_preboot_mount: &Path, target_vgid: &str) -> Result<()> {
    let groups = list_volume_groups()?;
    let Some(mac_vgid) = find_macintosh_hd_vgid(&groups) else {
        return Ok(());
    };
    let src = PathBuf::from(format!(
        "/System/Volumes/Preboot/{mac_vgid}/var/db/AdminUserRecoveryInfo.plist"
    ));
    if !src.is_file() {
        return Ok(());
    }
    let dst = target_preboot_mount
        .join(target_vgid)
        .join("var/db/AdminUserRecoveryInfo.plist");
    if let Some(parent) = dst.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::copy(&src, &dst)?;
    let _ = Command::new("chflags")
        .args(["schg", &dst.to_string_lossy()])
        .status();
    Ok(())
}

#[derive(Debug, Clone)]
struct ApfsVolumeSnap {
    disk: String,
    roles: Vec<String>,
}

#[derive(Debug, Clone)]
struct ApfsContainerSnap {
    disk: String,
    physical_store: String,
    volumes: Vec<ApfsVolumeSnap>,
}

fn snapshot_apfs_containers() -> Result<Vec<ApfsContainerSnap>> {
    let output = Command::new("diskutil")
        .args(["apfs", "list", "-plist"])
        .output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: "diskutil apfs list -plist".into(),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    let val = Value::from_reader(std::io::Cursor::new(&output.stdout))
        .map_err(|e| CoreError::Apfs(format!("failed parsing diskutil apfs list -plist: {e}")))?;
    let containers = val
        .as_dictionary()
        .and_then(|d| d.get("Containers"))
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();

    let mut out = Vec::new();
    for c in containers {
        let Some(cd) = c.as_dictionary() else {
            continue;
        };
        let disk = cd
            .get("ContainerReference")
            .and_then(|v| v.as_string())
            .unwrap_or("")
            .to_string();
        let physical_store = cd
            .get("PhysicalStores")
            .and_then(|v| v.as_array())
            .and_then(|a| a.first())
            .and_then(|p| p.as_dictionary())
            .and_then(|pd| pd.get("DeviceIdentifier"))
            .and_then(|v| v.as_string())
            .unwrap_or("")
            .to_string();
        let vols = cd
            .get("Volumes")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| {
                        let vd = v.as_dictionary()?;
                        let vdisk = vd.get("DeviceIdentifier")?.as_string()?.to_string();
                        let roles = vd
                            .get("Roles")
                            .and_then(|r| r.as_array())
                            .map(|ra| {
                                ra.iter()
                                    .filter_map(|s| s.as_string().map(|x| x.to_string()))
                                    .collect()
                            })
                            .unwrap_or_default();
                        Some(ApfsVolumeSnap { disk: vdisk, roles })
                    })
                    .collect()
            })
            .unwrap_or_default();
        out.push(ApfsContainerSnap {
            disk,
            physical_store,
            volumes: vols,
        });
    }
    Ok(out)
}

fn snapshot_container_volumes(container_disk: &str) -> Result<Vec<ApfsVolumeSnap>> {
    let all = snapshot_apfs_containers()?;
    all.into_iter()
        .find(|c| c.disk == container_disk)
        .map(|c| c.volumes)
        .ok_or_else(|| CoreError::Apfs(format!("container {container_disk} not found")))
}

fn find_role_disk(vols: &[ApfsVolumeSnap], role: &str) -> Result<String> {
    vols.iter()
        .find(|v| v.roles.iter().any(|r| r == role))
        .map(|v| v.disk.clone())
        .ok_or_else(|| CoreError::Apfs(format!("APFS volume with role `{role}` not found")))
}

fn ensure_mounted(disk: &str) -> Result<PathBuf> {
    if let Some(mp) = read_diskutil_info(disk)?.mount_point {
        return Ok(mp);
    }
    run_diskutil(&["mount", disk])?;
    read_diskutil_info(disk)?
        .mount_point
        .ok_or_else(|| CoreError::Apfs(format!("mounted {disk} but no Mount Point reported")))
}

fn run_diskutil(args: &[&str]) -> Result<()> {
    let output = Command::new("diskutil").args(args).output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("diskutil {}", args.join(" ")),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    Ok(())
}

fn write_file_creating_dirs(path: &Path, bytes: &[u8]) -> Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::write(path, bytes)?;
    Ok(())
}

fn copy_dir_all(src: &Path, dst: &Path) -> Result<()> {
    std::fs::create_dir_all(dst)?;
    for entry in std::fs::read_dir(src)? {
        let entry = entry?;
        let ty = entry.file_type()?;
        let target = dst.join(entry.file_name());
        if ty.is_dir() {
            copy_dir_all(&entry.path(), &target)?;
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
    fn allows_macos_27_2_initial_apfs_roles() {
        assert!(is_allowed_initial_apfs_role(&[]));
        assert!(is_allowed_initial_apfs_role(&["Update".into()]));
        assert!(is_allowed_initial_apfs_role(&["VM".into()]));
        assert!(is_allowed_initial_apfs_role(&["Preboot".into(), "Recovery".into()]));
        assert!(!is_allowed_initial_apfs_role(&["System".into()]));
    }

    #[test]
    fn patches_system_version_for_stub_and_flips_1tr_markers() {
        let raw = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductVersion</key><string>27.2.1</string>
  <key>ProductUserVisibleVersion</key><string>27.2.1</string>
</dict></plist>"#;
        let patched = patch_system_version_for_stub(raw).unwrap();
        let s = String::from_utf8(patched).unwrap();
        assert!(s.contains("27.2.1 (stub)"));

        // Verify post-enroll marker restore flips .IAPhysicalMedia & SystemVersion-disabled.plist back
        let tmp = std::env::temp_dir().join(format!("os-stub-marker-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(tmp.join("System/Library/CoreServices")).unwrap();
        std::fs::write(tmp.join(".IAPhysicalMedia"), IA_PHYSICAL_MEDIA_PLIST).unwrap();
        std::fs::write(
            tmp.join("System/Library/CoreServices/SystemVersion-disabled.plist"),
            raw,
        )
        .unwrap();

        restore_post_enroll_markers(&tmp).unwrap();
        assert!(!tmp.join(".IAPhysicalMedia").exists());
        assert!(tmp.join("IAPhysicalMedia-disabled.plist").is_file());
        assert!(tmp.join("System/Library/CoreServices/SystemVersion.plist").is_file());
        assert!(!tmp.join("System/Library/CoreServices/SystemVersion-disabled.plist").exists());

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
