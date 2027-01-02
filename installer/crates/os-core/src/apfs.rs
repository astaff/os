use std::path::Path;
use std::process::Command;

use crate::error::{CoreError, Result};

/// Minimum host and stub macOS version required (`macOS >= 27.2`, no backwards compatibility).
pub const MIN_HOST_MACOS_MAJOR: u32 = 27;
pub const MIN_HOST_MACOS_MINOR: u32 = 2;
pub const MIN_STUB_MACOS_MAJOR: u32 = 27;
pub const MIN_STUB_MACOS_MINOR: u32 = 2;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VolumeRole {
    System,
    Data,
    Other(String),
}

impl VolumeRole {
    fn parse(s: &str) -> Self {
        match s.trim() {
            "System" => Self::System,
            "Data" => Self::Data,
            other => Self::Other(other.to_string()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VolumeMember {
    pub disk: String,
    pub role: VolumeRole,
    pub name: String,
    pub volume_uuid: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VolumeGroup {
    pub container_disk: String,
    pub vgid: String,
    pub members: Vec<VolumeMember>,
}

impl VolumeGroup {
    pub fn system_member(&self) -> Option<&VolumeMember> {
        self.members.iter().find(|m| m.role == VolumeRole::System)
    }

    pub fn data_member(&self) -> Option<&VolumeMember> {
        self.members.iter().find(|m| m.role == VolumeRole::Data)
    }

    pub fn display_name(&self) -> &str {
        self.system_member()
            .or_else(|| self.members.first())
            .map(|m| m.name.as_str())
            .unwrap_or("<unnamed>")
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MacOsVersion {
    pub product_version: String,
    pub build_version: String,
    pub major: u32,
    pub minor: u32,
    pub patch: u32,
}

impl MacOsVersion {
    pub fn is_at_least(&self, major: u32, minor: u32) -> bool {
        (self.major, self.minor) >= (major, minor)
    }

    pub fn is_27_2_1_or_newer(&self) -> bool {
        (self.major, self.minor, self.patch) >= (27, 2, 1)
    }
}

/// Parses the stdout of `diskutil apfs listVolumeGroups`.
pub fn parse_list_volume_groups(output: &str) -> Vec<VolumeGroup> {
    let mut groups: Vec<VolumeGroup> = Vec::new();
    let mut current_container = String::new();
    let mut current_group: Option<VolumeGroup> = None;
    let mut cur_disk: Option<String> = None;
    let mut cur_role: Option<VolumeRole> = None;
    let mut cur_name: Option<String> = None;
    let mut cur_uuid: Option<String> = None;

    let flush_member = |group: &mut Option<VolumeGroup>,
                        disk: &mut Option<String>,
                        role: &mut Option<VolumeRole>,
                        name: &mut Option<String>,
                        uuid: &mut Option<String>| {
        if let (Some(g), Some(d), Some(r)) = (group.as_mut(), disk.take(), role.take()) {
            g.members.push(VolumeMember {
                disk: d,
                role: r,
                name: name.take().unwrap_or_default(),
                volume_uuid: uuid.take().unwrap_or_default(),
            });
        } else {
            *disk = None;
            *role = None;
            *name = None;
            *uuid = None;
        }
    };

    for raw_line in output.lines() {
        let stripped = raw_line.trim_start_matches(|c: char| {
            c.is_whitespace() || matches!(c, '|' | '+' | '-' | '>')
        });

        if let Some(rest) = stripped.strip_prefix("Container ") {
            flush_member(
                &mut current_group,
                &mut cur_disk,
                &mut cur_role,
                &mut cur_name,
                &mut cur_uuid,
            );
            if let Some(g) = current_group.take() {
                groups.push(g);
            }
            if let Some(disk) = rest.split_whitespace().next() {
                current_container = disk.to_string();
            }
            continue;
        }

        if let Some(rest) = stripped.strip_prefix("Volume Group ") {
            flush_member(
                &mut current_group,
                &mut cur_disk,
                &mut cur_role,
                &mut cur_name,
                &mut cur_uuid,
            );
            if let Some(g) = current_group.take() {
                groups.push(g);
            }
            let vgid = rest.split_whitespace().next().unwrap_or("").to_string();
            current_group = Some(VolumeGroup {
                container_disk: current_container.clone(),
                vgid,
                members: Vec::new(),
            });
            continue;
        }

        if let Some(rest) = stripped.strip_prefix("APFS Volume Disk (Role):") {
            flush_member(
                &mut current_group,
                &mut cur_disk,
                &mut cur_role,
                &mut cur_name,
                &mut cur_uuid,
            );
            let val = rest.trim();
            // Format: "disk4s1 (System)"
            if let Some((disk_part, role_part)) = val.split_once('(') {
                cur_disk = Some(disk_part.trim().to_string());
                cur_role = Some(VolumeRole::parse(role_part.trim_end_matches(')')));
            } else {
                cur_disk = Some(val.to_string());
                cur_role = Some(VolumeRole::Other(String::new()));
            }
            continue;
        }

        if let Some(rest) = stripped.strip_prefix("Name:") {
            cur_name = Some(rest.trim().to_string());
            continue;
        }

        if let Some(rest) = stripped.strip_prefix("Volume UUID:") {
            cur_uuid = Some(rest.trim().to_string());
            continue;
        }
    }

    flush_member(
        &mut current_group,
        &mut cur_disk,
        &mut cur_role,
        &mut cur_name,
        &mut cur_uuid,
    );
    if let Some(g) = current_group.take() {
        groups.push(g);
    }

    groups
}

/// Hard-refusal guard: returns `Err(CoreError::ProtectedVolumeGroup)` if `vg` is
/// `Macintosh HD`, `Macintosh HD - Data`, or matches any protected VGID (such as
/// the currently booted main macOS Volume Group UUID).
pub fn assert_not_protected_vgid(vg: &VolumeGroup, protected_vgids: &[String]) -> Result<()> {
    if vg.vgid.trim().is_empty() {
        return Err(CoreError::Apfs("Volume Group has empty VGID".into()));
    }

    for member in &vg.members {
        let lower = member.name.trim().to_ascii_lowercase();
        if lower == "macintosh hd"
            || lower == "macintosh hd - data"
            || lower.starts_with("macintosh hd")
        {
            return Err(CoreError::ProtectedVolumeGroup {
                vgid: vg.vgid.clone(),
                name: member.name.clone(),
            });
        }
    }

    let vgid_upper = vg.vgid.trim().to_ascii_uppercase();
    for prot in protected_vgids {
        if !prot.trim().is_empty() && prot.trim().to_ascii_uppercase() == vgid_upper {
            return Err(CoreError::ProtectedVolumeGroup {
                vgid: vg.vgid.clone(),
                name: vg.display_name().to_string(),
            });
        }
    }

    Ok(())
}

/// Convenience helper: finds the `Macintosh HD` Volume Group UUID from parsed groups.
pub fn find_macintosh_hd_vgid(groups: &[VolumeGroup]) -> Option<String> {
    groups
        .iter()
        .find(|vg| {
            vg.members.iter().any(|m| {
                let l = m.name.trim().to_ascii_lowercase();
                l == "macintosh hd" || l == "macintosh hd - data"
            })
        })
        .map(|vg| vg.vgid.clone())
}

/// Parses an Apple `SystemVersion.plist` XML string and validates macOS >= 27.2.
pub fn parse_and_verify_stub_version(plist_xml: &str) -> Result<MacOsVersion> {
    let product_version = extract_plist_string(plist_xml, "ProductVersion").ok_or_else(|| {
        CoreError::Apfs("SystemVersion.plist missing <key>ProductVersion</key>".into())
    })?;
    let build_version =
        extract_plist_string(plist_xml, "ProductBuildVersion").unwrap_or_default();

    let mut nums = product_version.split('.').map(|p| p.parse::<u32>());
    let major = nums
        .next()
        .transpose()
        .map_err(|e| CoreError::Apfs(format!("invalid major version in `{product_version}`: {e}")))?
        .ok_or_else(|| CoreError::Apfs(format!("empty ProductVersion `{product_version}`")))?;
    let minor = nums
        .next()
        .transpose()
        .map_err(|e| CoreError::Apfs(format!("invalid minor version in `{product_version}`: {e}")))?
        .unwrap_or(0);
    let patch = nums
        .next()
        .transpose()
        .map_err(|e| CoreError::Apfs(format!("invalid patch version in `{product_version}`: {e}")))?
        .unwrap_or(0);

    let ver = MacOsVersion {
        product_version: product_version.clone(),
        build_version: build_version.clone(),
        major,
        minor,
        patch,
    };

    if !ver.is_at_least(MIN_STUB_MACOS_MAJOR, MIN_STUB_MACOS_MINOR) {
        return Err(CoreError::UnsupportedMacOsVersion {
            found: product_version,
            build: build_version,
            min_major: MIN_STUB_MACOS_MAJOR,
            min_minor: MIN_STUB_MACOS_MINOR,
        });
    }

    Ok(ver)
}

/// Reads and verifies `<stub_mount>/System/Library/CoreServices/SystemVersion.plist`.
pub fn verify_stub_mount_version(stub_mount: &Path) -> Result<MacOsVersion> {
    let plist_path = stub_mount.join("System/Library/CoreServices/SystemVersion.plist");
    let xml = std::fs::read_to_string(&plist_path).map_err(|e| {
        CoreError::Apfs(format!("failed to read {}: {e}", plist_path.display()))
    })?;
    parse_and_verify_stub_version(&xml)
}

/// Reads and verifies `<host_root>/System/Library/CoreServices/SystemVersion.plist`,
/// requiring host macOS `>= 27.2` (no pre-27.2 backwards compatibility).
pub fn verify_host_macos_version(host_root: &Path) -> Result<MacOsVersion> {
    verify_stub_mount_version(host_root)
}

fn extract_plist_string(xml: &str, key: &str) -> Option<String> {
    let needle = format!("<key>{key}</key>");
    let key_idx = xml.find(&needle)?;
    let after = &xml[key_idx + needle.len()..];
    let str_start = after.find("<string>")? + "<string>".len();
    let rest = &after[str_start..];
    let str_end = rest.find("</string>")?;
    Some(rest[..str_end].trim().to_string())
}

/// Runs `diskutil apfs listVolumeGroups` (read-only) and parses the output.
pub fn list_volume_groups() -> Result<Vec<VolumeGroup>> {
    let output = Command::new("diskutil")
        .args(["apfs", "listVolumeGroups"])
        .output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: "diskutil apfs listVolumeGroups".into(),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    Ok(parse_list_volume_groups(&String::from_utf8_lossy(
        &output.stdout,
    )))
}

/// Resolves a stub Volume Group by VGID or volume name, while hard-refusing
/// `Macintosh HD` and any protected VGID.
pub fn resolve_stub_volume_group(
    groups: &[VolumeGroup],
    target: &str,
    protected_vgids: &[String],
) -> Result<VolumeGroup> {
    let target_trim = target.trim();
    let vg = groups
        .iter()
        .find(|g| {
            g.vgid.eq_ignore_ascii_case(target_trim)
                || g.members
                    .iter()
                    .any(|m| m.name.eq_ignore_ascii_case(target_trim))
        })
        .ok_or_else(|| {
            CoreError::Apfs(format!(
                "APFS Volume Group matching `{target_trim}` not found"
            ))
        })?;

    assert_not_protected_vgid(vg, protected_vgids)?;
    Ok(vg.clone())
}

/// Runs `diskutil unmount force <disk>` on every member of `vg` before cleanup
/// (hurdle #7 / 1.3: avoids `fseventsd` `-69888` error).
pub fn unmount_volume_group_force(vg: &VolumeGroup, protected_vgids: &[String]) -> Result<()> {
    assert_not_protected_vgid(vg, protected_vgids)?;
    for member in &vg.members {
        let output = Command::new("diskutil")
            .args(["unmount", "force", &member.disk])
            .output()?;
        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr);
            // Already unmounted is fine during cleanup
            if !stderr.contains("already unmounted") && !stderr.contains("not currently mounted") {
                return Err(CoreError::CommandFailed {
                    cmd: format!("diskutil unmount force {}", member.disk),
                    status: output.status.code(),
                    stderr: stderr.trim().to_string(),
                });
            }
        }
    }
    Ok(())
}

/// Safely deletes a stub APFS Volume Group:
/// 1. Hard-refuses `Macintosh HD` / protected VGIDs.
/// 2. Force-unmounts all member volumes (`diskutil unmount force`).
/// 3. Runs `diskutil apfs deleteVolumeGroup <VGID>`.
pub fn delete_volume_group_safe(vg: &VolumeGroup, protected_vgids: &[String]) -> Result<()> {
    assert_not_protected_vgid(vg, protected_vgids)?;
    unmount_volume_group_force(vg, protected_vgids)?;
    let output = Command::new("diskutil")
        .args(["apfs", "deleteVolumeGroup", &vg.vgid])
        .output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("diskutil apfs deleteVolumeGroup {}", vg.vgid),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_APFS_GROUPS: &str = "\
APFS Containers (4 found)
|
+-- Container disk1 D0585C3E-CFDF-4425-B49C-34672103490D
|   |
|   +-> No Volume Groups among 4 Volumes
|
+-- Container disk4 23B92DDD-F276-4F86-A0FA-359BA828845E
    |
    +-> Volume Group CD585B25-1C19-479F-933E-A6A6DC6F1EF6
    |   =================================================
    |   APFS Volume Disk (Role):   disk4s1 (System)
    |   Name:                      Macintosh HD
    |   Volume UUID:               0A060066-FF19-450A-B57F-E259D24BC57A
    |   Capacity Consumed:         13758459904 B (13.8 GB)
    |   -------------------------------------------------
    |   APFS Volume Disk (Role):   disk4s5 (Data)
    |   Name:                      Data
    |   Volume UUID:               CD585B25-1C19-479F-933E-A6A6DC6F1EF6
    |   Capacity Consumed:         1256937136128 B (1.3 TB)
    |
    +-> Volume Group BC13945E-43F1-44F4-BF9D-32C27801731D
        =================================================
        APFS Volume Disk (Role):   disk4s7 (Data)
        Name:                      OS27 - Data
        Volume UUID:               BC13945E-43F1-44F4-BF9D-32C27801731D
        Capacity Consumed:         8662507520 B (8.7 GB)
        -------------------------------------------------
        APFS Volume Disk (Role):   disk4s8 (System)
        Name:                      OS27
        Volume UUID:               2EDF90ED-4F0A-4AD3-B3BB-D08EBA68B8B4
        Capacity Consumed:         13754667008 B (13.8 GB)
";

    #[test]
    fn parses_real_diskutil_apfs_list_volume_groups() {
        let groups = parse_list_volume_groups(SAMPLE_APFS_GROUPS);
        assert_eq!(groups.len(), 2);
        assert_eq!(groups[0].vgid, "CD585B25-1C19-479F-933E-A6A6DC6F1EF6");
        assert_eq!(groups[0].container_disk, "disk4");
        assert_eq!(groups[0].members.len(), 2);
        assert_eq!(groups[0].system_member().unwrap().name, "Macintosh HD");

        assert_eq!(groups[1].vgid, "BC13945E-43F1-44F4-BF9D-32C27801731D");
        assert_eq!(groups[1].system_member().unwrap().name, "OS27");
        assert_eq!(groups[1].data_member().unwrap().name, "OS27 - Data");
    }

    #[test]
    fn hard_refuses_macintosh_hd_by_name_and_by_vgid() {
        let groups = parse_list_volume_groups(SAMPLE_APFS_GROUPS);
        let mac_hd = &groups[0];
        let os27 = &groups[1];

        // Refused by name even with empty protected list
        let err = assert_not_protected_vgid(mac_hd, &[]).unwrap_err();
        assert!(matches!(err, CoreError::ProtectedVolumeGroup { .. }));

        // Refused via resolve_stub_volume_group by VGID
        let err2 = resolve_stub_volume_group(
            &groups,
            "CD585B25-1C19-479F-933E-A6A6DC6F1EF6",
            &[],
        )
        .unwrap_err();
        assert!(matches!(err2, CoreError::ProtectedVolumeGroup { .. }));

        // Refused if an arbitrary VGID is in protected_vgids
        let err3 = assert_not_protected_vgid(
            os27,
            &["bc13945e-43f1-44f4-bf9d-32c27801731d".to_string()],
        )
        .unwrap_err();
        assert!(matches!(err3, CoreError::ProtectedVolumeGroup { .. }));

        // Allowed for OS27 when only Macintosh HD is protected
        let mac_vgid = find_macintosh_hd_vgid(&groups).unwrap();
        let resolved =
            resolve_stub_volume_group(&groups, "OS27", &[mac_vgid]).expect("OS27 is allowed");
        assert_eq!(resolved.vgid, "BC13945E-43F1-44F4-BF9D-32C27801731D");
    }

    #[test]
    fn verifies_stub_macos_27_2_plus_and_rejects_26_x() {
        let plist_27_2_1 = r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>26B131</string>
  <key>ProductName</key><string>macOS</string>
  <key>ProductVersion</key><string>27.2.1</string>
</dict></plist>"#;
        let ver = parse_and_verify_stub_version(plist_27_2_1).unwrap();
        assert_eq!(ver.major, 27);
        assert_eq!(ver.minor, 2);
        assert_eq!(ver.patch, 1);
        assert!(ver.is_27_2_1_or_newer());

        let plist_26_6_2 = r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>25G99</string>
  <key>ProductName</key><string>macOS</string>
  <key>ProductVersion</key><string>26.6.2</string>
</dict></plist>"#;
        let err = parse_and_verify_stub_version(plist_26_6_2).unwrap_err();
        assert!(matches!(err, CoreError::UnsupportedMacOsVersion { .. }));

        // Exact 27.2.0 host SystemVersion.plist succeeds; 27.1 and 15.6 are rejected
        let tmp = std::env::temp_dir().join(format!("os-core-host-macos-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let cs_dir = tmp.join("System/Library/CoreServices");
        std::fs::create_dir_all(&cs_dir).unwrap();

        std::fs::write(
            cs_dir.join("SystemVersion.plist"),
            r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>ProductBuildVersion</key><string>26B123</string>
  <key>ProductVersion</key><string>27.2</string>
</dict></plist>"#,
        )
        .unwrap();
        let host_ok = verify_host_macos_version(&tmp).unwrap();
        assert_eq!((host_ok.major, host_ok.minor, host_ok.patch), (27, 2, 0));

        for old_ver in ["27.1.2", "26.5", "15.6", "14.0"] {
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
            let e = verify_host_macos_version(&tmp).unwrap_err();
            assert!(
                matches!(e, CoreError::UnsupportedMacOsVersion { .. }),
                "expected UnsupportedMacOsVersion for {old_ver}, got {e:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&tmp);
    }
}
