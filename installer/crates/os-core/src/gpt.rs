use std::path::PathBuf;
use std::process::Command;

use crate::error::{CoreError, Result};

/// Default Apple Silicon NVMe sector size (4096 bytes).
pub const DEFAULT_SECTOR_SIZE: u64 = 4096;

/// Minimum required contiguous free space for install (40 GiB).
pub const MIN_INSTALL_FREE_BYTES: u64 = 40 * 1024 * 1024 * 1024;

/// Apple APFS GPT partition type GUID.
pub const APFS_TYPE_GUID: &str = "7C3457EF-0000-11AA-AA11-00306543ECAC";

/// EFI System Partition GPT type GUID.
pub const EFI_TYPE_GUID: &str = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B";

/// Linux Filesystem Data GPT type GUID.
pub const LINUX_FS_TYPE_GUID: &str = "0FC63DAF-8483-4772-8E79-3D69D8477DE4";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GptEntryKind {
    Meta,
    Free,
    Partition,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GptEntry {
    pub start: u64,
    pub size: u64,
    pub index: Option<u32>,
    pub contents: String,
    pub kind: GptEntryKind,
}

impl GptEntry {
    pub fn size_bytes(&self, sector_size: u64) -> u64 {
        self.size.saturating_mul(sector_size)
    }

    pub fn size_gib(&self, sector_size: u64) -> f64 {
        self.size_bytes(sector_size) as f64 / (1024.0 * 1024.0 * 1024.0)
    }

    pub fn is_apfs(&self) -> bool {
        self.kind == GptEntryKind::Partition
            && self
                .contents
                .to_ascii_uppercase()
                .contains(APFS_TYPE_GUID)
    }
}

const GPT_META_LABELS: &[&str] = &[
    "PMBR",
    "Pri GPT header",
    "Pri GPT table",
    "Sec GPT table",
    "Sec GPT header",
    "MBR",
];

/// Parses the stdout of `gpt -r show <disk>`.
///
/// Hurdle #1 fix by construction: an empty `contents` column (`""`) is ALWAYS
/// classified as `GptEntryKind::Free` and NEVER as `GptEntryKind::Meta`.
pub fn parse_gpt_show(output: &str) -> Result<Vec<GptEntry>> {
    let mut entries = Vec::new();

    for raw_line in output.lines() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }
        // Skip header line: "start size index contents"
        if line.starts_with("start") && line.contains("contents") {
            continue;
        }

        let mut parts = line.split_whitespace();
        let start_str = match parts.next() {
            Some(s) => s,
            None => continue,
        };
        let size_str = parts.next().ok_or_else(|| {
            CoreError::GptParse(format!("missing size column in line: `{raw_line}`"))
        })?;

        let start: u64 = start_str.parse().map_err(|e| {
            CoreError::GptParse(format!("invalid start sector `{start_str}`: {e}"))
        })?;
        let size: u64 = size_str.parse().map_err(|e| {
            CoreError::GptParse(format!("invalid size `{size_str}`: {e}"))
        })?;

        let rest: Vec<&str> = parts.collect();
        if rest.is_empty() {
            // Empty contents == "" -> unallocated contiguous free space (NEVER Meta!)
            entries.push(GptEntry {
                start,
                size,
                index: None,
                contents: String::new(),
                kind: GptEntryKind::Free,
            });
            continue;
        }

        // Distinguish indexed partitions (`<index> <contents...>`) from metadata (`<contents...>`).
        let (index, contents) = if let Ok(idx) = rest[0].parse::<u32>() {
            let c = rest[1..].join(" ");
            (Some(idx), c)
        } else {
            (None, rest.join(" "))
        };

        let kind = if contents.is_empty() {
            GptEntryKind::Free
        } else if index.is_none() && GPT_META_LABELS.iter().any(|m| *m == contents) {
            GptEntryKind::Meta
        } else {
            GptEntryKind::Partition
        };

        entries.push(GptEntry {
            start,
            size,
            index,
            contents,
            kind,
        });
    }

    if entries.is_empty() {
        return Err(CoreError::GptParse(
            "no GPT entries parsed from `gpt -r show` output".into(),
        ));
    }

    Ok(entries)
}

/// Returns the largest contiguous `Free` region if it is at least `min_bytes`.
pub fn verify_free_space(
    entries: &[GptEntry],
    sector_size: u64,
    min_bytes: u64,
) -> Result<GptEntry> {
    let best = entries
        .iter()
        .filter(|e| e.kind == GptEntryKind::Free)
        .max_by_key(|e| e.size);

    match best {
        Some(entry) if entry.size_bytes(sector_size) >= min_bytes => Ok(entry.clone()),
        Some(entry) => Err(CoreError::InsufficientFreeSpace {
            found_gib: entry.size_gib(sector_size),
            required_gib: min_bytes as f64 / (1024.0 * 1024.0 * 1024.0),
        }),
        None => Err(CoreError::InsufficientFreeSpace {
            found_gib: 0.0,
            required_gib: min_bytes as f64 / (1024.0 * 1024.0 * 1024.0),
        }),
    }
}

/// Returns the largest contiguous `Free` region located after the first APFS container
/// partition, requiring at least `min_bytes`.
pub fn verify_free_space_after_apfs(
    entries: &[GptEntry],
    sector_size: u64,
    min_bytes: u64,
) -> Result<GptEntry> {
    let apfs_end = entries
        .iter()
        .find(|e| e.is_apfs())
        .map(|e| e.start.saturating_add(e.size))
        .unwrap_or(0);

    let after_apfs: Vec<GptEntry> = entries
        .iter()
        .filter(|e| e.kind == GptEntryKind::Free && e.start >= apfs_end)
        .cloned()
        .collect();

    verify_free_space(&after_apfs, sector_size, min_bytes)
}

/// Runs `gpt -r show <disk>` (read-only) and parses the result.
pub fn read_gpt(disk: &str) -> Result<Vec<GptEntry>> {
    let output = Command::new("gpt").args(["-r", "show", disk]).output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("gpt -r show {disk}"),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    parse_gpt_show(&stdout)
}

/// Parsed subset of `diskutil info <device>`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DiskInfo {
    pub device_identifier: String,
    pub device_node: String,
    pub volume_name: Option<String>,
    pub mount_point: Option<PathBuf>,
    pub partition_type: Option<String>,
    pub part_uuid: Option<String>,
    pub volume_uuid: Option<String>,
    pub block_size: Option<u64>,
    pub disk_size_bytes: Option<u64>,
    pub partition_offset: Option<u64>,
}

/// Parses `diskutil info <device>` stdout.
///
/// Always lowercases `part_uuid` so it matches Linux `PARTUUID=` conventions.
pub fn parse_diskutil_info(output: &str) -> DiskInfo {
    let mut info = DiskInfo::default();

    for line in output.lines() {
        let Some((k, v)) = line.split_once(':') else {
            continue;
        };
        let key = k.trim();
        let val = v.trim();
        if val.is_empty() {
            continue;
        }
        match key {
            "Device Identifier" => info.device_identifier = val.to_string(),
            "Device Node" => info.device_node = val.to_string(),
            "Volume Name" => {
                if !val.starts_with("Not applicable") {
                    info.volume_name = Some(val.to_string());
                }
            }
            "Mount Point" => {
                if !val.starts_with("Not applicable") {
                    info.mount_point = Some(PathBuf::from(val));
                }
            }
            "Partition Type" => info.partition_type = Some(val.to_string()),
            "Disk / Partition UUID" => info.part_uuid = Some(val.to_ascii_lowercase()),
            "Volume UUID" => info.volume_uuid = Some(val.to_ascii_lowercase()),
            "Device Block Size" => {
                if let Some(num) = val.split_whitespace().next() {
                    if let Ok(bs) = num.parse::<u64>() {
                        info.block_size = Some(bs);
                    }
                }
            }
            "Disk Size" => {
                // Format: "536.9 MB (536870912 Bytes) (exactly ...)"
                if let Some(start) = val.find('(') {
                    let after = &val[start + 1..];
                    if let Some(num) = after.split_whitespace().next() {
                        if let Ok(bytes) = num.parse::<u64>() {
                            info.disk_size_bytes = Some(bytes);
                        }
                    }
                }
            }
            "Partition Offset" => {
                // Format: "1739742478336 Bytes (424741816 4096-Byte-Device-Blocks)"
                if let Some(num) = val.split_whitespace().next() {
                    if let Ok(bytes) = num.parse::<u64>() {
                        info.partition_offset = Some(bytes);
                    }
                }
            }
            _ => {}
        }
    }

    info
}

/// Runs `diskutil info <device>` (read-only) and parses the result.
pub fn read_diskutil_info(device: &str) -> Result<DiskInfo> {
    let output = Command::new("diskutil").args(["info", device]).output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("diskutil info {device}"),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    Ok(parse_diskutil_info(&String::from_utf8_lossy(&output.stdout)))
}

/// Lists all live BSD partition slice identifiers on `disk` (e.g. `["disk0s1", "disk0s2", "disk0s5", "disk0s3"]`)
/// via `diskutil list -plist <disk>`.
///
/// Note: On macOS, live BSD slice numbers can diverge from on-disk GPT slot indices after
/// `diskutil addPartition` / `eraseVolume` (e.g. Recovery stays `disk0s3` while a newly inserted
/// GPT slot 3 becomes `disk0s5`). Always resolve live BSD device names rather than formatting
/// `disk0s<gpt_index>`.
pub fn list_disk_slices(disk: &str) -> Result<Vec<String>> {
    let output = Command::new("diskutil")
        .args(["list", "-plist", disk])
        .output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("diskutil list -plist {disk}"),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }
    let val = plist::Value::from_reader_xml(&output.stdout[..])
        .map_err(|e| CoreError::GptParse(format!("failed parsing `diskutil list -plist {disk}`: {e}")))?;
    let mut slices = Vec::new();
    if let Some(arr) = val
        .as_dictionary()
        .and_then(|d| d.get("AllDisksAndPartitions"))
        .and_then(|v| v.as_array())
    {
        for entry in arr {
            if let Some(parts) = entry
                .as_dictionary()
                .and_then(|d| d.get("Partitions"))
                .and_then(|v| v.as_array())
            {
                for p in parts {
                    if let Some(id) = p
                        .as_dictionary()
                        .and_then(|d| d.get("DeviceIdentifier"))
                        .and_then(|v| v.as_string())
                    {
                        slices.push(id.to_string());
                    }
                }
            }
        }
    }
    Ok(slices)
}

/// Resolves the live macOS BSD slice identifier (e.g. `"disk0s5"`) for a GPT partition
/// starting at `start_bytes` (`entry.start * sector_size`).
pub fn resolve_live_slice_by_offset(disk: &str, start_bytes: u64) -> Result<String> {
    let slices = list_disk_slices(disk)?;
    for slice in &slices {
        if let Ok(info) = read_diskutil_info(slice) {
            if info.partition_offset == Some(start_bytes) {
                return Ok(slice.clone());
            }
        }
    }
    Err(CoreError::GptParse(format!(
        "could not resolve live BSD slice on {disk} at byte offset {start_bytes} (live slices: {slices:?})"
    )))
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_GPT_WITH_FREE: &str = "\
      start       size  index  contents
          0          1         PMBR
          1          1         Pri GPT header
          2          4         Pri GPT table
          6     128000      1  GPT part - 52414944-0000-11AA-AA11-00306543ECAC
     128006  400000000      2  GPT part - 7C3457EF-0000-11AA-AA11-00306543ECAC
  400128006   64000000
  464128006    1310720      3  GPT part - 52637672-7900-11AA-AA11-00306543ECAC
  465438726          4         Sec GPT table
  465438730          1         Sec GPT header
";

    const SAMPLE_GPT_NO_FREE: &str = "\
      start       size  index  contents
          0          1         PMBR
          1          1         Pri GPT header
          2          4         Pri GPT table
          6     128000      1  GPT part - 52414944-0000-11AA-AA11-00306543ECAC
     128006  400000000      2  GPT part - 7C3457EF-0000-11AA-AA11-00306543ECAC
  400128006    1310720      3  GPT part - 52637672-7900-11AA-AA11-00306543ECAC
  401438726          4         Sec GPT table
  401438730          1         Sec GPT header
";

    #[test]
    fn empty_contents_is_classified_as_free_never_meta() {
        let entries = parse_gpt_show(SAMPLE_GPT_WITH_FREE).unwrap();
        let free_entries: Vec<&GptEntry> = entries
            .iter()
            .filter(|e| e.kind == GptEntryKind::Free)
            .collect();
        assert_eq!(free_entries.len(), 1);
        assert_eq!(free_entries[0].start, 400_128_006);
        assert_eq!(free_entries[0].size, 64_000_000);
        assert_eq!(free_entries[0].contents, "");
        assert_eq!(free_entries[0].index, None);

        // Verify meta entries are strictly metadata headers/tables
        let meta_entries: Vec<&GptEntry> = entries
            .iter()
            .filter(|e| e.kind == GptEntryKind::Meta)
            .collect();
        assert_eq!(meta_entries.len(), 5);
        assert!(meta_entries.iter().all(|e| !e.contents.is_empty()));
    }

    #[test]
    fn verify_free_space_succeeds_for_244_gib_gap() {
        let entries = parse_gpt_show(SAMPLE_GPT_WITH_FREE).unwrap();
        let free = verify_free_space(&entries, DEFAULT_SECTOR_SIZE, MIN_INSTALL_FREE_BYTES)
            .expect("64M * 4096B = ~244 GiB should pass >= 40 GiB check");
        assert_eq!(free.size, 64_000_000);

        let after =
            verify_free_space_after_apfs(&entries, DEFAULT_SECTOR_SIZE, MIN_INSTALL_FREE_BYTES)
                .expect("gap is after APFS container");
        assert_eq!(after.start, 400_128_006);
    }

    #[test]
    fn verify_free_space_fails_when_below_40_gib() {
        let small_gap = "\
      start       size  index  contents
          0          1         PMBR
          1          1         Pri GPT header
          2          4         Pri GPT table
          6  400000000      1  GPT part - 7C3457EF-0000-11AA-AA11-00306543ECAC
  400000006    5000000
  405000006          4         Sec GPT table
  405000010          1         Sec GPT header
";
        let entries = parse_gpt_show(small_gap).unwrap();
        let err = verify_free_space(&entries, DEFAULT_SECTOR_SIZE, MIN_INSTALL_FREE_BYTES)
            .unwrap_err();
        assert!(matches!(err, CoreError::InsufficientFreeSpace { .. }));
    }

    #[test]
    fn verify_free_space_fails_when_no_free_gap() {
        let entries = parse_gpt_show(SAMPLE_GPT_NO_FREE).unwrap();
        let err = verify_free_space(&entries, DEFAULT_SECTOR_SIZE, MIN_INSTALL_FREE_BYTES)
            .unwrap_err();
        assert!(matches!(err, CoreError::InsufficientFreeSpace { found_gib, .. } if found_gib == 0.0));
    }

    #[test]
    fn parse_diskutil_info_extracts_lowercased_partuuid_and_block_size() {
        let sample = "\
   Device Identifier:         disk0s6
   Device Node:               /dev/disk0s6
   Volume Name:               Not applicable (no file system)
   Mounted:                   Not applicable (no file system)
   Partition Type:            Linux Filesystem
   Disk / Partition UUID:     46CEBFFE-ED10-4B7E-A15F-DB8E14FCBA14
   Disk Size:                 248.4 GB (248388780032 Bytes) (exactly 485134336 512-Byte-Units)
   Device Block Size:         4096 Bytes
   Partition Offset:          1739742478336 Bytes (424741816 4096-Byte-Device-Blocks)
";
        let info = parse_diskutil_info(sample);
        assert_eq!(info.device_identifier, "disk0s6");
        assert_eq!(info.device_node, "/dev/disk0s6");
        assert_eq!(info.volume_name, None);
        assert_eq!(
            info.part_uuid.as_deref(),
            Some("46cebffe-ed10-4b7e-a15f-db8e14fcba14")
        );
        assert_eq!(info.block_size, Some(4096));
        assert_eq!(info.disk_size_bytes, Some(248_388_780_032));
        assert_eq!(info.partition_offset, Some(1_739_742_478_336));
    }
}
