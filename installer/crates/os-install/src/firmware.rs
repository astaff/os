use std::fs::File;
use std::io::Write;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};

/// Relative firmware archive paths in strict preference order (hurdle #13):
/// 1. `vendorfw/firmware.tar` (Linux `/lib/firmware` layout: `brcm/brcmfmac4388c2-*`, `brcm/brcmbt4388c2-*`)
/// 2. `asahi/all_firmware.tar.gz` (fallback only if `vendorfw/firmware.tar` is absent)
pub const PREFERRED_FIRMWARE_RELPATHS: &[&str] = &[
    "vendorfw/firmware.tar",
    "asahi/all_firmware.tar.gz",
];

/// Default macOS system firmware root for Priority 3 native extraction on factory Macs.
pub const MACOS_SYSTEM_FIRMWARE_ROOT: &str = "/usr/share/firmware";

const WIFI_CHIP_DIR: &str = "wifi/C-4388__s-C2";
const BT_DIR: &str = "bluetooth";
const ANTENNA_SKUS: &[&str] = &["X0", "X2", "X3", "ID"];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FirmwareCandidate {
    pub source_path: PathBuf,
    pub rel_path: String,
    pub is_vendorfw: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NativeFirmwarePlan {
    pub system_root: PathBuf,
    pub wifi_files: Vec<(String, PathBuf, bool)>, // (tar_path, src_path, is_nvram_txt)
    pub bt_files: Vec<(String, PathBuf)>,         // (tar_path, src_path)
    pub symlinks: Vec<(String, String)>,          // (tar_path, target_basename)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FirmwareSource {
    Archive(FirmwareCandidate),
    NativeMacOs(NativeFirmwarePlan),
}

/// Discovers locally extracted Apple firmware across `search_roots`, strictly preferring
/// `vendorfw/firmware.tar` over `asahi/all_firmware.tar.gz` across ALL roots.
///
/// Zero proprietary firmware blobs are bundled or redistributed by the installer.
pub fn discover_local_firmware(search_roots: &[PathBuf]) -> Option<FirmwareCandidate> {
    for &rel in PREFERRED_FIRMWARE_RELPATHS {
        for root in search_roots {
            let candidate = root.join(rel);
            if candidate.is_file() {
                return Some(FirmwareCandidate {
                    source_path: candidate,
                    rel_path: rel.to_string(),
                    is_vendorfw: rel == "vendorfw/firmware.tar",
                });
            }
        }
    }
    None
}

/// Priority 1–3 firmware discovery:
/// 1. `<root>/vendorfw/firmware.tar`
/// 2. `<root>/asahi/all_firmware.tar.gz`
/// 3. Native macOS extraction from `system_fw_root` (`/usr/share/firmware`)
pub fn discover_firmware_source(
    search_roots: &[PathBuf],
    system_fw_root: &Path,
) -> Option<FirmwareSource> {
    if let Some(archive) = discover_local_firmware(search_roots) {
        return Some(FirmwareSource::Archive(archive));
    }
    discover_native_j616c_firmware(system_fw_root).map(FirmwareSource::NativeMacOs)
}

/// Inspects `system_fw_root` (`/usr/share/firmware`) for J616c BCM4388C2 (`apple,hostomel`)
/// Wi-Fi and Bluetooth firmware files.
pub fn discover_native_j616c_firmware(system_fw_root: &Path) -> Option<NativeFirmwarePlan> {
    let wifi_dir = system_fw_root.join(WIFI_CHIP_DIR);
    let bt_dir = system_fw_root.join(BT_DIR);

    let mut wifi_files: Vec<(String, PathBuf, bool)> = Vec::new();
    let mut symlinks: Vec<(String, String)> = Vec::new();

    // Wi-Fi core blobs (C-4388__s-C2/hostomel.*)
    let wifi_map: &[(&str, &str, bool)] = &[
        (
            "hostomel.trx",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.bin",
            false,
        ),
        (
            "hostomel.sig",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.sig",
            false,
        ),
        (
            "hostomel.clmb",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.clm_blob",
            false,
        ),
        (
            "hostomel.txcb",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.txcap_blob",
            false,
        ),
        (
            "P-hostomel_M-WLMT_V-a__m-4.9.txt",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel-WLMT-a-4.9.txt",
            true,
        ),
        (
            "P-hostomel_M-WLMT_V-u__m-4.9.txt",
            "brcm/brcmfmac4388c2-pcie.apple,hostomel-WLMT-u-4.9.txt",
            true,
        ),
    ];

    let mut has_bin = false;
    let mut has_sig = false;
    let mut has_clm = false;
    let mut has_txcap = false;
    let mut has_nvram_a = false;
    let mut has_nvram_u = false;

    for &(src_name, tar_name, is_nvram) in wifi_map {
        let p = wifi_dir.join(src_name);
        if p.is_file() {
            wifi_files.push((tar_name.to_string(), p, is_nvram));
            match src_name {
                "hostomel.trx" => has_bin = true,
                "hostomel.sig" => has_sig = true,
                "hostomel.clmb" => has_clm = true,
                "hostomel.txcb" => has_txcap = true,
                "P-hostomel_M-WLMT_V-a__m-4.9.txt" => has_nvram_a = true,
                "P-hostomel_M-WLMT_V-u__m-4.9.txt" => has_nvram_u = true,
                _ => {}
            }
        }
    }

    // Add SKU symlinks (`X0`, `X2`, `X3`, `ID`) + base `.txt` fallback
    for &sku in ANTENNA_SKUS {
        if has_bin {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}.bin"),
                "brcmfmac4388c2-pcie.apple,hostomel.bin".to_string(),
            ));
        }
        if has_sig {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}.sig"),
                "brcmfmac4388c2-pcie.apple,hostomel.sig".to_string(),
            ));
        }
        if has_clm {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}.clm_blob"),
                "brcmfmac4388c2-pcie.apple,hostomel.clm_blob".to_string(),
            ));
        }
        if has_txcap {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}.txcap_blob"),
                "brcmfmac4388c2-pcie.apple,hostomel.txcap_blob".to_string(),
            ));
        }
        if has_nvram_a {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}-WLMT-a-4.9.txt"),
                "brcmfmac4388c2-pcie.apple,hostomel-WLMT-a-4.9.txt".to_string(),
            ));
        }
        if has_nvram_u {
            symlinks.push((
                format!("brcm/brcmfmac4388c2-pcie.apple,hostomel-{sku}-WLMT-u-4.9.txt"),
                "brcmfmac4388c2-pcie.apple,hostomel-WLMT-u-4.9.txt".to_string(),
            ));
        }
    }
    if has_nvram_a {
        symlinks.push((
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.txt".to_string(),
            "brcmfmac4388c2-pcie.apple,hostomel-WLMT-a-4.9.txt".to_string(),
        ));
    } else if has_nvram_u {
        symlinks.push((
            "brcm/brcmfmac4388c2-pcie.apple,hostomel.txt".to_string(),
            "brcmfmac4388c2-pcie.apple,hostomel-WLMT-u-4.9.txt".to_string(),
        ));
    }

    // Bluetooth blobs: BCM4388C2_*_Hostomel_*_{AMKOR,USI}_*.{bin,ptb}
    let mut bt_files: Vec<(String, PathBuf)> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(&bt_dir) {
        let mut names: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_file())
            .collect();
        names.sort();

        for (vendor_marker, vendor_code) in [("AMKOR", "a"), ("USI", "u")] {
            for ext in ["bin", "ptb"] {
                if let Some(found) = names.iter().rev().find(|p| {
                    let Some(fname) = p.file_name().and_then(|s| s.to_str()) else {
                        return false;
                    };
                    fname.starts_with("BCM4388C2_")
                        && fname.contains("_Hostomel_")
                        && fname.contains(&format!("_{vendor_marker}_"))
                        && fname.ends_with(&format!(".{ext}"))
                }) {
                    bt_files.push((
                        format!("brcm/brcmbt4388c2-apple,hostomel-{vendor_code}.{ext}"),
                        found.clone(),
                    ));
                }
            }
        }
    }

    // Add vendorless Bluetooth fallback symlinks (`brcmbt4388c2-apple,hostomel.{bin,ptb}`)
    for ext in ["bin", "ptb"] {
        let primary = format!("brcm/brcmbt4388c2-apple,hostomel-a.{ext}");
        let secondary = format!("brcm/brcmbt4388c2-apple,hostomel-u.{ext}");
        if bt_files.iter().any(|(p, _)| p == &primary) {
            symlinks.push((
                format!("brcm/brcmbt4388c2-apple,hostomel.{ext}"),
                format!("brcmbt4388c2-apple,hostomel-a.{ext}"),
            ));
        } else if bt_files.iter().any(|(p, _)| p == &secondary) {
            symlinks.push((
                format!("brcm/brcmbt4388c2-apple,hostomel.{ext}"),
                format!("brcmbt4388c2-apple,hostomel-u.{ext}"),
            ));
        }
    }

    if wifi_files.is_empty() && bt_files.is_empty() {
        return None;
    }

    Some(NativeFirmwarePlan {
        system_root: system_fw_root.to_path_buf(),
        wifi_files,
        bt_files,
        symlinks,
    })
}

/// Sanitizes an Apple Broadcom `.txt` NVRAM file for Linux `brcmfmac`:
/// strips `#` comment lines, blank lines, and `\r`, preserving `key=value\n` entries.
pub fn sanitize_brcm_nvram(raw: &[u8]) -> Vec<u8> {
    let text = String::from_utf8_lossy(raw);
    let mut out = String::with_capacity(raw.len());
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        // Strip inline `#` comments if any (keep key=value)
        let clean = match trimmed.find('#') {
            Some(idx) => trimmed[..idx].trim_end(),
            None => trimmed,
        };
        if clean.contains('=') {
            out.push_str(clean);
            out.push('\n');
        }
    }
    out.into_bytes()
}

/// Builds a deterministic POSIX USTAR `firmware.tar` containing `brcm/...` files
/// extracted natively from macOS `/usr/share/firmware/` (zero external tools).
pub fn build_native_firmware_tar(plan: &NativeFirmwarePlan, dest_tar: &Path) -> Result<usize> {
    if let Some(parent) = dest_tar.parent() {
        std::fs::create_dir_all(parent)
            .with_context(|| format!("failed creating {}", parent.display()))?;
    }
    let mut f = File::create(dest_tar)
        .with_context(|| format!("failed creating {}", dest_tar.display()))?;

    write_tar_dir(&mut f, "brcm/")?;
    let mut count = 0usize;

    for (tar_path, src_path, is_nvram) in &plan.wifi_files {
        let raw = std::fs::read(src_path)
            .with_context(|| format!("failed reading {}", src_path.display()))?;
        let data = if *is_nvram {
            sanitize_brcm_nvram(&raw)
        } else {
            raw
        };
        write_tar_file(&mut f, tar_path, &data)?;
        count += 1;
    }

    for (tar_path, target) in &plan.symlinks {
        write_tar_symlink(&mut f, tar_path, target)?;
        count += 1;
    }

    for (tar_path, src_path) in &plan.bt_files {
        let data = std::fs::read(src_path)
            .with_context(|| format!("failed reading {}", src_path.display()))?;
        write_tar_file(&mut f, tar_path, &data)?;
        count += 1;
    }

    // Collect J616c `apple/` device-local vendor blobs (pure Rust, zero external tools):
    //   1. `apple/tpmtfw-j616c.bin`   — Trackpad MTP HIDF (from Preboot J616c_Multitouch.im4p)
    //   2. `apple/isp_2224_01XX.dat`  — IMX958 ISP tuning setfile (from /usr/sbin/appleh16camerad)
    //   3. `apple/ispane-j616c.afpp`  — H16 ANE MLVNR + Face/Body Detection bundle
    let mut apple_files: Vec<(&'static str, Vec<u8>)> = Vec::new();

    match discover_j616c_multitouch_im4p() {
        Some(im4p_path) => match std::fs::read(&im4p_path) {
            Ok(im4p_bytes) => match extract_multitouch_hidf_from_im4p(&im4p_bytes) {
                Ok(hidf_bin) => {
                    apple_files.push(("apple/tpmtfw-j616c.bin", hidf_bin));
                }
                Err(e) => {
                    eprintln!(
                        "warning: failed converting {} to HIDF trackpad firmware: {e}",
                        im4p_path.display()
                    );
                }
            },
            Err(e) => {
                eprintln!(
                    "warning: failed reading trackpad firmware {}: {e}",
                    im4p_path.display()
                );
            }
        },
        None => {
            eprintln!("warning: J616c_Multitouch.im4p not found under /System/Volumes/Preboot; trackpad multitouch firmware not staged");
        }
    }

    match collect_j616c_isp_setfile() {
        Ok(Some(setfile_bytes)) => {
            apple_files.push(("apple/isp_2224_01XX.dat", setfile_bytes));
        }
        Ok(None) => {
            eprintln!("warning: IMX958 ISP setfile (isp_2224_01XX.dat) not found on macOS; camera ISP tuning not staged");
        }
        Err(e) => {
            eprintln!("warning: failed extracting IMX958 ISP setfile: {e}");
        }
    }

    match discover_j616c_ispane_afpp() {
        Some(afpp_path) => match std::fs::read(&afpp_path) {
            Ok(afpp_bytes) if !afpp_bytes.is_empty() => {
                apple_files.push(("apple/ispane-j616c.afpp", afpp_bytes));
            }
            Ok(_) => {
                eprintln!("warning: {} is empty; camera ANE bundle not staged", afpp_path.display());
            }
            Err(e) => {
                eprintln!("warning: failed reading {}: {e}", afpp_path.display());
            }
        },
        None => {
            eprintln!("warning: J616c ispane.afpp not found on macOS; camera ANE MLVNR bundle not staged");
        }
    }

    if !apple_files.is_empty() {
        write_tar_dir(&mut f, "apple/")?;
        for (tar_path, data) in apple_files {
            write_tar_file(&mut f, tar_path, &data)?;
            count += 1;
        }
    }

    // Two 512-byte zero blocks terminate a POSIX tar archive.
    f.write_all(&[0u8; 1024])?;
    f.sync_all()?;
    Ok(count)
}

/// Locates macOS Preboot's `J616c_Multitouch.im4p` for local trackpad firmware extraction.
fn discover_j616c_multitouch_im4p() -> Option<PathBuf> {
    let preboot = Path::new("/System/Volumes/Preboot");
    let entries = std::fs::read_dir(preboot).ok()?;
    for entry in entries.flatten() {
        let cand = entry.path().join("restore/Firmware/J616c_Multitouch.im4p");
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

/// Exact IMX958 (`0x22240106`, platform `0x5`) J616c ISP setfile magic and length (`0x6ff4`).
pub const IMX958_SETFILE_MAGIC: [u8; 4] = [0x22, 0x24, 0x01, 0x06];
pub const IMX958_SETFILE_LEN: usize = 0x6ff4;

/// Extracts the J616c IMX958 (`0x22240106`, `28,660` bytes) ISP sensor tuning setfile
/// from a raw `appleh16camerad` binary image (never `0x22260101`).
pub fn extract_isp_2224_setfile_from_bytes(camerad: &[u8]) -> Option<Vec<u8>> {
    let mut pos = 0usize;
    while pos + IMX958_SETFILE_LEN <= camerad.len() {
        let rel = camerad[pos..]
            .windows(4)
            .position(|w| w == IMX958_SETFILE_MAGIC)?;
        let off = pos + rel;
        if off + IMX958_SETFILE_LEN > camerad.len() {
            return None;
        }
        let candidate = &camerad[off..off + IMX958_SETFILE_LEN];
        // Validate TLV section marker `0xc003` (LSC section, big- or little-endian) is present
        let has_lsc = candidate
            .windows(2)
            .any(|w| w == [0xc0, 0x03] || w == [0x03, 0xc0]);
        if has_lsc {
            return Some(candidate.to_vec());
        }
        pos = off + 4;
    }
    None
}

/// Collects `isp_2224_01XX.dat` locally on macOS (standalone file if present, otherwise
/// extracted directly from `/usr/sbin/appleh16camerad`).
fn collect_j616c_isp_setfile() -> Result<Option<Vec<u8>>> {
    for standalone in [
        "/usr/share/firmware/isp/isp_2224_01XX.dat",
        "/usr/standalone/firmware/isp/isp_2224_01XX.dat",
    ] {
        let p = Path::new(standalone);
        if p.is_file() {
            let bytes = std::fs::read(p)
                .with_context(|| format!("failed reading {}", p.display()))?;
            if bytes.len() == IMX958_SETFILE_LEN && bytes.starts_with(&IMX958_SETFILE_MAGIC) {
                return Ok(Some(bytes));
            }
        }
    }

    let camerad_path = Path::new("/usr/sbin/appleh16camerad");
    if camerad_path.is_file() {
        let camerad = std::fs::read(camerad_path)
            .with_context(|| format!("failed reading {}", camerad_path.display()))?;
        return Ok(extract_isp_2224_setfile_from_bytes(&camerad));
    }

    Ok(None)
}

/// Locates J616c's H16 ANE MLVNR + Face/Body Detection bundle (`ispane.afpp`) on macOS.
fn discover_j616c_ispane_afpp() -> Option<PathBuf> {
    let candidates = [
        "/System/Library/Isp/afpp/j616c/ispane.afpp",
        "/usr/share/firmware/ispane/ispane-j616c.afpp",
        "/usr/standalone/firmware/ispane/ispane-j616c.afpp",
    ];
    for c in candidates {
        let p = Path::new(c);
        if p.is_file() {
            return Some(p.to_path_buf());
        }
    }
    None
}

#[derive(Debug, Clone)]
enum MtVal {
    NoneMarker,
    Bool(bool),
    Int(u64),
    Str(String),
    Bytes(Vec<u8>),
    Array(Vec<MtVal>),
    Dict(Vec<(String, MtVal)>),
}

/// Pure-Rust converter from Apple `J616c_Multitouch.im4p` (`mtfw` XML plist with `ID`/`IDREF`)
/// to Linux `dockchannel-hid` `HIDF` binary format (`apple/tpmtfw-j616c.bin`), matching
/// `asahi_firmware/multitouch.py`'s `plist_to_bin_trackpad`.
pub fn extract_multitouch_hidf_from_im4p(im4p: &[u8]) -> Result<Vec<u8>> {
    let start = im4p
        .windows(6)
        .position(|w| w == b"<dict>")
        .context("IM4P missing <dict> XML plist payload")?;
    let mut xml = &im4p[start..];
    while xml.last() == Some(&0) {
        xml = &xml[..xml.len() - 1];
    }
    let xml_str = std::str::from_utf8(xml).context("IM4P XML payload is not UTF-8/ASCII")?;

    let mut idmap = std::collections::HashMap::<String, MtVal>::new();
    let mut pos = 0usize;
    let root = parse_xml_val(xml_str, &mut pos, &mut idmap)?;

    let MtVal::Dict(top) = root else {
        bail!("Multitouch XML root is not <dict>");
    };
    let mut trackpad_list = top
        .into_iter()
        .find(|(k, _)| k.starts_with("C1FD"))
        .map(|(_, v)| v)
        .context("Multitouch plist missing C1FD* trackpad key")?;

    // Blank out bInterfaceNumber on non-HIDRecorder interface configs (asahi_firmware/multitouch.py)
    if let MtVal::Array(ref mut items) = trackpad_list {
        for item in items.iter_mut() {
            if let MtVal::Dict(ref mut d) = item {
                let is_config = d.iter().any(|(k, v)| {
                    k == "Type" && matches!(v, MtVal::Str(s) if s == "Config")
                });
                if is_config {
                    if let Some((_, MtVal::Dict(ref mut cfg))) =
                        d.iter_mut().find(|(k, _)| k == "Config")
                    {
                        if let Some((_, MtVal::Array(ref mut ifaces))) =
                            cfg.iter_mut().find(|(k, _)| k == "Interface Config")
                        {
                            for iface in ifaces.iter_mut() {
                                if let MtVal::Dict(ref mut idict) = iface {
                                    let is_recorder =
                                        idict.iter().any(|(k, _)| k == "HIDRecorder Descriptor");
                                    if !is_recorder {
                                        if let Some((_, v)) =
                                            idict.iter_mut().find(|(k, _)| k == "bInterfaceNumber")
                                        {
                                            *v = MtVal::NoneMarker;
                                        } else {
                                            idict.push((
                                                "bInterfaceNumber".to_string(),
                                                MtVal::NoneMarker,
                                            ));
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    let mut blob = Vec::new();
    let mut iface_offset: Option<u32> = None;
    serialize_mt_val(&trackpad_list, &mut blob, &mut iface_offset)?;
    let iface_off = iface_offset.context("Multitouch plist missing bInterfaceNumber offset")?;

    let mut out = Vec::with_capacity(32 + blob.len());
    out.extend_from_slice(b"HIDF");
    out.extend_from_slice(&1u32.to_le_bytes());
    out.extend_from_slice(&32u32.to_le_bytes());
    out.extend_from_slice(&(blob.len() as u32).to_le_bytes());
    out.extend_from_slice(&iface_off.to_le_bytes());
    out.extend_from_slice(&[0u8; 12]);
    out.extend_from_slice(&blob);
    Ok(out)
}

fn serialize_mt_val(val: &MtVal, out: &mut Vec<u8>, iface_offset: &mut Option<u32>) -> Result<()> {
    match val {
        MtVal::NoneMarker => {
            if iface_offset.is_some() {
                bail!("duplicate bInterfaceNumber placeholder");
            }
            *iface_offset = Some(out.len() as u32);
            out.push(0x00);
        }
        MtVal::Bool(true) => out.push(0xf5),
        MtVal::Bool(false) => out.push(0xf4),
        MtVal::Dict(entries) => {
            if entries.len() >= 0x10 {
                bail!("dict too large for HIDF encoder: {}", entries.len());
            }
            out.push(0xa0 + entries.len() as u8);
            for (k, v) in entries {
                serialize_mt_val(&MtVal::Str(k.clone()), out, iface_offset)?;
                serialize_mt_val(v, out, iface_offset)?;
            }
        }
        MtVal::Array(items) => {
            if items.len() >= 0x18 {
                bail!("array too large for HIDF encoder: {}", items.len());
            }
            out.push(0x80 + items.len() as u8);
            for v in items {
                serialize_mt_val(v, out, iface_offset)?;
            }
        }
        MtVal::Str(s) => {
            let mut bytes = s.as_bytes().to_vec();
            bytes.push(0);
            let l = bytes.len();
            if l < 0x18 {
                out.push(0x60 + l as u8);
            } else if l <= 0xff {
                out.push(0x78);
                out.push(l as u8);
            } else {
                bail!("string too long for HIDF encoder: {l}");
            }
            out.extend_from_slice(&bytes);
        }
        MtVal::Int(n) => {
            let n = *n;
            if n < 0x18 {
                out.push(n as u8);
            } else if n <= 0xff {
                out.push(0x18);
                out.push(n as u8);
            } else if n <= 0xffff {
                out.push(0x19);
                out.extend_from_slice(&(n as u16).to_be_bytes());
            } else {
                out.push(0x1a);
                out.extend_from_slice(&(n as u32).to_be_bytes());
            }
        }
        MtVal::Bytes(b) => {
            if b.len() > 0xffff {
                bail!("bytes blob too large for HIDF encoder: {}", b.len());
            }
            // Align so payload starts on a 4-byte boundary after the 3-byte (0x59, u16 BE) header
            let rem = (out.len() + 3) % 4;
            if rem != 0 {
                for _ in 0..(4 - rem) {
                    out.push(0xd3);
                }
            }
            out.push(0x59);
            out.extend_from_slice(&(b.len() as u16).to_be_bytes());
            out.extend_from_slice(b);
        }
    }
    Ok(())
}

fn skip_ws(s: &str, pos: &mut usize) {
    let b = s.as_bytes();
    while *pos < b.len() && b[*pos].is_ascii_whitespace() {
        *pos += 1;
    }
}

fn parse_attr<'a>(tag_body: &'a str, attr: &str) -> Option<&'a str> {
    let pat = format!("{attr}=\"");
    let start = tag_body.find(&pat)? + pat.len();
    let rest = &tag_body[start..];
    let end = rest.find('"')?;
    Some(&rest[..end])
}

fn parse_xml_val(
    s: &str,
    pos: &mut usize,
    idmap: &mut std::collections::HashMap<String, MtVal>,
) -> Result<MtVal> {
    skip_ws(s, pos);
    if !s[*pos..].starts_with('<') {
        bail!("expected '<' at offset {}", *pos);
    }
    let gt = s[*pos..].find('>').context("unterminated XML tag")? + *pos;
    let tag_inner = &s[*pos + 1..gt];
    *pos = gt + 1;

    let self_closing = tag_inner.ends_with('/');
    let tag_clean = tag_inner.trim_end_matches('/').trim();
    let tag_name = tag_clean.split_whitespace().next().unwrap_or("");
    let id_attr = parse_attr(tag_clean, "ID").map(str::to_string);
    let idref_attr = parse_attr(tag_clean, "IDREF").map(str::to_string);

    if let Some(ref r) = idref_attr {
        if !self_closing {
            let close = format!("</{tag_name}>");
            if let Some(rel) = s[*pos..].find(&close) {
                *pos += rel + close.len();
            }
        }
        return idmap
            .get(r)
            .cloned()
            .with_context(|| format!("unresolved IDREF=\"{r}\""));
    }

    let val = match tag_name {
        "true" => MtVal::Bool(true),
        "false" => MtVal::Bool(false),
        "integer" => {
            let end = s[*pos..].find("</integer>").context("missing </integer>")? + *pos;
            let txt = s[*pos..end].trim();
            *pos = end + "</integer>".len();
            let n = if let Some(hex) = txt.strip_prefix("0x").or_else(|| txt.strip_prefix("0X")) {
                u64::from_str_radix(hex, 16)?
            } else {
                txt.parse::<u64>()?
            };
            MtVal::Int(n)
        }
        "string" => {
            if self_closing {
                MtVal::Str(String::new())
            } else {
                let end = s[*pos..].find("</string>").context("missing </string>")? + *pos;
                let txt = s[*pos..end].to_string();
                *pos = end + "</string>".len();
                MtVal::Str(txt)
            }
        }
        "data" => {
            if self_closing {
                MtVal::Bytes(Vec::new())
            } else {
                let end = s[*pos..].find("</data>").context("missing </data>")? + *pos;
                let b64 = &s[*pos..end];
                *pos = end + "</data>".len();
                MtVal::Bytes(decode_b64_bytes(b64)?)
            }
        }
        "array" => {
            let mut items = Vec::new();
            if !self_closing {
                loop {
                    skip_ws(s, pos);
                    if s[*pos..].starts_with("</array>") {
                        *pos += "</array>".len();
                        break;
                    }
                    items.push(parse_xml_val(s, pos, idmap)?);
                }
            }
            MtVal::Array(items)
        }
        "dict" => {
            let mut entries = Vec::new();
            if !self_closing {
                loop {
                    skip_ws(s, pos);
                    if s[*pos..].starts_with("</dict>") {
                        *pos += "</dict>".len();
                        break;
                    }
                    if !s[*pos..].starts_with("<key>") {
                        bail!("expected <key> in <dict> at offset {}", *pos);
                    }
                    *pos += "<key>".len();
                    let kend = s[*pos..].find("</key>").context("missing </key>")? + *pos;
                    let key = s[*pos..kend].to_string();
                    *pos = kend + "</key>".len();
                    let v = parse_xml_val(s, pos, idmap)?;
                    entries.push((key, v));
                }
            }
            MtVal::Dict(entries)
        }
        other => bail!("unsupported XML plist tag <{other}>"),
    };

    if let Some(id) = id_attr {
        idmap.insert(id, val.clone());
    }
    Ok(val)
}

fn decode_b64_bytes(input: &str) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = 0u32;
    let mut bits = 0u8;
    for b in input.bytes() {
        if b.is_ascii_whitespace() || b == b'=' {
            continue;
        }
        let v = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => bail!("invalid base64 byte: {b}"),
        };
        buf = (buf << 6) | (v as u32);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push(((buf >> bits) & 0xff) as u8);
        }
    }
    Ok(out)
}

fn write_tar_dir<W: Write>(w: &mut W, name: &str) -> Result<()> {
    let hdr = build_ustar_header(name, b'5', 0o755, 0, "")?;
    w.write_all(&hdr)?;
    Ok(())
}

fn write_tar_file<W: Write>(w: &mut W, name: &str, data: &[u8]) -> Result<()> {
    let hdr = build_ustar_header(name, b'0', 0o644, data.len() as u64, "")?;
    w.write_all(&hdr)?;
    w.write_all(data)?;
    let rem = data.len() % 512;
    if rem != 0 {
        let pad = 512 - rem;
        w.write_all(&vec![0u8; pad])?;
    }
    Ok(())
}

fn write_tar_symlink<W: Write>(w: &mut W, name: &str, target: &str) -> Result<()> {
    let hdr = build_ustar_header(name, b'2', 0o777, 0, target)?;
    w.write_all(&hdr)?;
    Ok(())
}

fn build_ustar_header(
    name: &str,
    typeflag: u8,
    mode: u32,
    size: u64,
    linkname: &str,
) -> Result<[u8; 512]> {
    if name.len() >= 100 {
        bail!("tar entry name too long ({} >= 100): {name}", name.len());
    }
    if linkname.len() >= 100 {
        bail!(
            "tar symlink target too long ({} >= 100): {linkname}",
            linkname.len()
        );
    }

    let mut hdr = [0u8; 512];
    hdr[0..name.len()].copy_from_slice(name.as_bytes());
    write_octal(&mut hdr[100..108], mode as u64, 7);
    write_octal(&mut hdr[108..116], 0, 7); // uid
    write_octal(&mut hdr[116..124], 0, 7); // gid
    write_octal(&mut hdr[124..136], size, 11);
    write_octal(&mut hdr[136..148], 0, 11); // deterministic mtime = 0
    hdr[148..156].fill(b' '); // checksum placeholder
    hdr[156] = typeflag;
    hdr[157..157 + linkname.len()].copy_from_slice(linkname.as_bytes());
    hdr[257..263].copy_from_slice(b"ustar\0");
    hdr[263..265].copy_from_slice(b"00");
    hdr[265..269].copy_from_slice(b"root");
    hdr[297..301].copy_from_slice(b"root");

    let chksum: u32 = hdr.iter().map(|&b| b as u32).sum();
    let chk_str = format!("{chksum:06o}\0 ");
    hdr[148..156].copy_from_slice(chk_str.as_bytes());
    Ok(hdr)
}

fn write_octal(dst: &mut [u8], val: u64, digits: usize) {
    let s = format!("{val:0width$o}\0", width = digits);
    dst[..s.len()].copy_from_slice(s.as_bytes());
}

/// Stages firmware into `<esp_mount>/os-firstboot/`:
/// - Priority 1–2: copies `vendorfw/firmware.tar` (or `asahi/all_firmware.tar.gz`) if found.
/// - Priority 3: natively extracts J616c Wi-Fi + Bluetooth firmware from `/usr/share/firmware`
///   into `<esp_mount>/os-firstboot/firmware.tar`.
pub fn stage_local_firmware(
    search_roots: &[PathBuf],
    esp_mount: &Path,
    dry_run: bool,
) -> Result<Option<(String, PathBuf)>> {
    let Some(source) = discover_firmware_source(search_roots, Path::new(MACOS_SYSTEM_FIRMWARE_ROOT))
    else {
        return Ok(None);
    };

    let dest_dir = esp_mount.join("os-firstboot");
    match source {
        FirmwareSource::Archive(candidate) => {
            let filename = candidate
                .source_path
                .file_name()
                .context("firmware candidate missing filename")?;
            let dest_path = dest_dir.join(filename);
            if !dry_run {
                std::fs::create_dir_all(&dest_dir)
                    .with_context(|| format!("failed to create {}", dest_dir.display()))?;
                std::fs::copy(&candidate.source_path, &dest_path).with_context(|| {
                    format!(
                        "failed to stage firmware {} -> {}",
                        candidate.source_path.display(),
                        dest_path.display()
                    )
                })?;
            }
            Ok(Some((candidate.rel_path, dest_path)))
        }
        FirmwareSource::NativeMacOs(plan) => {
            let dest_path = dest_dir.join("firmware.tar");
            if !dry_run {
                build_native_firmware_tar(&plan, &dest_path)?;
            }
            Ok(Some((
                format!(
                    "native:{}:wifi={},bt={}",
                    plan.system_root.display(),
                    plan.wifi_files.len(),
                    plan.bt_files.len()
                ),
                dest_path,
            )))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prefers_vendorfw_over_all_firmware_tar_gz() {
        let tmp = std::env::temp_dir().join(format!("os-install-fw-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let root1 = tmp.join("esp1");
        let root2 = tmp.join("esp2");
        std::fs::create_dir_all(root1.join("asahi")).unwrap();
        std::fs::create_dir_all(root2.join("vendorfw")).unwrap();

        std::fs::write(root1.join("asahi/all_firmware.tar.gz"), b"legacy").unwrap();
        std::fs::write(root2.join("vendorfw/firmware.tar"), b"vendorfw").unwrap();

        // Even though root1 is listed first, vendorfw/firmware.tar in root2 MUST win!
        let found = discover_local_firmware(&[root1.clone(), root2.clone()]).unwrap();
        assert!(found.is_vendorfw);
        assert_eq!(found.rel_path, "vendorfw/firmware.tar");
        assert_eq!(found.source_path, root2.join("vendorfw/firmware.tar"));

        // Falls back to asahi/all_firmware.tar.gz only when vendorfw is absent
        let fallback = discover_local_firmware(&[root1]).unwrap();
        assert!(!fallback.is_vendorfw);
        assert_eq!(fallback.rel_path, "asahi/all_firmware.tar.gz");

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn sanitizes_brcm_nvram_text() {
        let raw = b"# Apple NVRAM comment\r\n\r\nNVRAMRev=$Rev: 992527 $\r\nsromrev=11 # inline\r\nccode=XZ\nnot_a_kv_line\n";
        let clean = sanitize_brcm_nvram(raw);
        let s = String::from_utf8(clean).unwrap();
        assert_eq!(s, "NVRAMRev=$Rev: 992527 $\nsromrev=11\nccode=XZ\n");
    }

    #[test]
    fn native_extraction_builds_valid_ustar_with_wifi_bt_and_symlinks() {
        let tmp =
            std::env::temp_dir().join(format!("os-install-native-fw-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let wifi = tmp.join(WIFI_CHIP_DIR);
        let bt = tmp.join(BT_DIR);
        std::fs::create_dir_all(&wifi).unwrap();
        std::fs::create_dir_all(&bt).unwrap();

        std::fs::write(wifi.join("hostomel.trx"), b"TRX_DATA").unwrap();
        std::fs::write(wifi.join("hostomel.clmb"), b"CLM_DATA").unwrap();
        std::fs::write(wifi.join("hostomel.txcb"), b"TXCAP_DATA").unwrap();
        std::fs::write(
            wifi.join("P-hostomel_M-WLMT_V-a__m-4.9.txt"),
            b"# comment\nsromrev=11\nccode=XZ\n",
        )
        .unwrap();
        std::fs::write(
            wifi.join("P-hostomel_M-WLMT_V-u__m-4.9.txt"),
            b"sromrev=11\nccode=US\n",
        )
        .unwrap();

        std::fs::write(
            bt.join("BCM4388C2_24.2.241.1921_PCIE_macOS_Willamette_Hostomel_CLPC_3ANT_OS_AMKOR_20260722.bin"),
            b"BT_AMKOR_BIN",
        )
        .unwrap();
        std::fs::write(
            bt.join("BCM4388C2_24.2.241.1922_PCIE_macOS_Willamette_Hostomel_CLPC_3ANT_OS_USI_20260722.bin"),
            b"BT_USI_BIN",
        )
        .unwrap();
        std::fs::write(
            bt.join("BCM4388C2_EVTv3_PCIE_macOS_Willamette_Hostomel_CLPC_3ANT_OS_AMKOR_K_R_20240919.ptb"),
            b"BT_AMKOR_PTB",
        )
        .unwrap();
        std::fs::write(
            bt.join("BCM4388C2_EVTv3_PCIE_macOS_Willamette_Hostomel_CLPC_3ANT_OS_USI_K_R_20240919.ptb"),
            b"BT_USI_PTB",
        )
        .unwrap();

        // Priority 3 kicks in when search_roots has no archive
        let src = discover_firmware_source(&[], &tmp).expect("should discover native firmware");
        let FirmwareSource::NativeMacOs(plan) = src else {
            panic!("expected NativeMacOs");
        };
        assert_eq!(plan.wifi_files.len(), 5);
        assert_eq!(plan.bt_files.len(), 4);
        assert_eq!(plan.symlinks.len(), 23); // 4 SKUs * 5 + base .txt + 2 vendorless BT symlinks

        let out_tar = tmp.join("firmware.tar");
        let entries = build_native_firmware_tar(&plan, &out_tar).unwrap();
        // 32 Wi-Fi/BT/symlink entries + up to 3 local Apple blobs (trackpad, ISP setfile, ISP ANE)
        assert!((32..=35).contains(&entries), "unexpected entry count: {entries}");

        let tar_bytes = std::fs::read(&out_tar).unwrap();
        assert_eq!(tar_bytes.len() % 512, 0);
        // Verify USTAR magic in first header
        assert_eq!(&tar_bytes[257..263], b"ustar\0");

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn extracts_imx958_setfile_from_synthetic_camerad() {
        let mut fake_bin = vec![0u8; 0x10000];
        let off = 0x2000;
        fake_bin[off..off + 4].copy_from_slice(&IMX958_SETFILE_MAGIC);
        fake_bin[off + 0x100..off + 0x102].copy_from_slice(&[0xc0, 0x03]);
        let extracted = extract_isp_2224_setfile_from_bytes(&fake_bin).unwrap();
        assert_eq!(extracted.len(), IMX958_SETFILE_LEN);
        assert_eq!(&extracted[..4], &IMX958_SETFILE_MAGIC);
    }
}
