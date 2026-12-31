use std::path::{Path, PathBuf};
use std::process::Command;

use crate::error::{CoreError, Result};
use crate::gpt::read_diskutil_info;

/// Mounts an EFI System Partition using `diskutil mount` (`fskit`-safe on macOS 27).
///
/// Hurdle #5 fix by construction: NEVER invokes `mount -t msdos`.
pub fn mount_esp(device: &str) -> Result<PathBuf> {
    let info_before = read_diskutil_info(device)?;
    if let Some(mp) = info_before.mount_point {
        return Ok(mp);
    }

    let output = Command::new("diskutil").args(["mount", device]).output()?;
    if !output.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("diskutil mount {device}"),
            status: output.status.code(),
            stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
        });
    }

    let info_after = read_diskutil_info(device)?;
    info_after.mount_point.ok_or_else(|| {
        CoreError::Esp(format!(
            "`diskutil mount {device}` succeeded but no Mount Point was reported"
        ))
    })
}

/// Unmounts an EFI System Partition using `diskutil unmount`.
pub fn unmount_esp(device: &str) -> Result<()> {
    let output = Command::new("diskutil")
        .args(["unmount", device])
        .output()?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        if !stderr.contains("already unmounted") && !stderr.contains("not currently mounted") {
            return Err(CoreError::CommandFailed {
                cmd: format!("diskutil unmount {device}"),
                status: output.status.code(),
                stderr: stderr.trim().to_string(),
            });
        }
    }
    Ok(())
}

/// RAII mount guard for an ESP mounted via `diskutil mount`.
pub struct EspMount {
    device: String,
    mount_point: PathBuf,
    unmount_on_drop: bool,
}

impl EspMount {
    pub fn mount(device: &str) -> Result<Self> {
        let already_mounted = read_diskutil_info(device)?.mount_point.is_some();
        let mount_point = mount_esp(device)?;
        Ok(Self {
            device: device.to_string(),
            mount_point,
            unmount_on_drop: !already_mounted,
        })
    }

    pub fn path(&self) -> &Path {
        &self.mount_point
    }

    pub fn unmount(mut self) -> Result<()> {
        self.unmount_on_drop = false;
        unmount_esp(&self.device)
    }
}

impl Drop for EspMount {
    fn drop(&mut self) {
        if self.unmount_on_drop {
            let _ = unmount_esp(&self.device);
        }
    }
}
