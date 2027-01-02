use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs::File;
use std::io::Write;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use os_core::hardware::{lookup_board, MacBookSpec};

/// Relative firmware archive paths in strict preference order (hurdle #13):
/// 1. `vendorfw/firmware.tar` (Linux `/lib/firmware` layout: `brcm/...`, `apple/...`)
/// 2. `asahi/all_firmware.tar.gz` (fallback only if `vendorfw/firmware.tar` is absent)
pub const PREFERRED_FIRMWARE_RELPATHS: &[&str] = &[
    "vendorfw/firmware.tar",
    "asahi/all_firmware.tar.gz",
];

/// Default macOS system firmware roots for Priority 3 native extraction on factory Macs.
pub const MACOS_SYSTEM_FIRMWARE_ROOT: &str = "/usr/share/firmware";
pub const MACOS_STANDALONE_FIRMWARE_ROOT: &str = "/usr/standalone/firmware";
pub const MACOS_PREBOOT_ROOT: &str = "/System/Volumes/Preboot";
pub const MACOS_ISP_AFPP_ROOT: &str = "/System/Library/Isp/afpp";
pub const MACOS_H16_CAMERAD_PATH: &str = "/usr/sbin/appleh16camerad";
pub const MACOS_H13_CAMERAD_PATH: &str = "/usr/sbin/appleh13camerad";
pub const MACOS_ISP_SETFILE_DIRS: &[&str] = &[
    "/usr/share/firmware/isp",
    "/usr/standalone/firmware/isp",
];

const BT_DIR: &str = "bluetooth";
const ANTENNA_SKUS: &[&str] = &["X0", "X2", "X3", "ID", "XX"];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FirmwareCandidate {
    pub source_path: PathBuf,
    pub rel_path: String,
    pub is_vendorfw: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NativeFirmwarePlan {
    pub board: String,
    pub brcm_board_type: String,
    pub has_touch_bar: bool,
    pub has_mtp_trackpad: bool,
    pub is_imx958_center_stage: bool,
    pub system_root: PathBuf,
    pub preboot_root: PathBuf,
    pub extra_firmware_roots: Vec<PathBuf>,
    pub isp_root: PathBuf,
    pub camerad_path: PathBuf,
    pub h13_camerad_path: PathBuf,
    pub isp_standalone_dirs: Vec<PathBuf>,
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

/// Priority 1–3 firmware discovery for a specific M1–M4 MacBook board:
/// 1. `<root>/vendorfw/firmware.tar`
/// 2. `<root>/asahi/all_firmware.tar.gz`
/// 3. Native macOS extraction from `system_fw_root` (`/usr/share/firmware`)
pub fn discover_firmware_source_for_board(
    search_roots: &[PathBuf],
    system_fw_root: &Path,
    spec: &MacBookSpec,
) -> Option<FirmwareSource> {
    if let Some(archive) = discover_local_firmware(search_roots) {
        return Some(FirmwareSource::Archive(archive));
    }
    discover_native_firmware_for_board(system_fw_root, spec).map(FirmwareSource::NativeMacOs)
}

/// Compatibility helper defaulting to `j616c` when no board spec is supplied.
#[allow(dead_code)]
pub fn discover_firmware_source(
    search_roots: &[PathBuf],
    system_fw_root: &Path,
) -> Option<FirmwareSource> {
    let spec = lookup_board("j616c")?;
    discover_firmware_source_for_board(search_roots, system_fw_root, spec)
}

/// Parses a Broadcom Wi-Fi chip directory name like `C-4388__s-C2` -> `("4388", "c2")`.
fn parse_wifi_chip_dir_name(name: &str) -> Option<(String, String)> {
    let rest = name.strip_prefix("C-")?;
    let (chip, rev_part) = rest.split_once("__s-")?;
    if chip.is_empty() || rev_part.is_empty() || !chip.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some((chip.to_string(), rev_part.to_ascii_lowercase()))
}

fn wifi_ext_map(ext: &str) -> Option<&'static str> {
    match ext {
        "trx" => Some("bin"),
        "sig" => Some("sig"),
        "clmb" => Some("clm_blob"),
        "txcb" => Some("txcap_blob"),
        "txt" => Some("txt"),
        _ => None,
    }
}

#[derive(Debug)]
struct ParsedWifiEntry {
    platform: String,
    antenna: Option<String>,
    module: Option<String>,
    vendor: Option<String>,
    minor: Option<String>,
    linux_ext: &'static str,
}

fn parse_wifi_rel_entry(rel_path: &Path) -> Option<ParsedWifiEntry> {
    let file_name = rel_path.file_name()?.to_str()?;
    if file_name.contains("_gen") {
        return None;
    }
    let (stem_base, ext) = file_name.rsplit_once('.')?;
    let linux_ext = wifi_ext_map(ext)?;

    // Build flattened idpath mirroring asahi_firmware/wifi.py
    let mut dir_parts: Vec<&str> = Vec::new();
    if let Some(parent) = rel_path.parent() {
        for comp in parent.components() {
            if let std::path::Component::Normal(s) = comp {
                let s = s.to_str()?;
                if !s.is_empty() {
                    dir_parts.push(s);
                }
            }
        }
    }
    let name_part = if ext == "txt" {
        stem_base.to_string()
    } else if stem_base.starts_with("P-") {
        stem_base.to_string()
    } else {
        format!("P-{stem_base}")
    };

    let joined = if dir_parts.is_empty() {
        name_part
    } else {
        format!("{}_{}", dir_parts.join("_"), name_part)
    };

    let mut platform: Option<String> = None;
    let mut antenna: Option<String> = None;
    let mut module: Option<String> = None;
    let mut vendor: Option<String> = None;
    let mut minor: Option<String> = None;

    for tok in joined.split('_') {
        if tok.is_empty() {
            continue;
        }
        let (k, v) = tok.split_once('-')?;
        match k {
            "P" => {
                if let Some((plat, ant)) = v.split_once('-') {
                    platform = Some(plat.to_string());
                    antenna = Some(ant.to_string());
                } else {
                    platform = Some(v.to_string());
                }
            }
            "M" => module = Some(v.to_string()),
            "V" => vendor = Some(v.to_string()),
            "m" => minor = Some(v.to_string()),
            _ => return None,
        }
    }

    Some(ParsedWifiEntry {
        platform: platform?,
        antenna,
        module,
        vendor,
        minor,
        linux_ext,
    })
}

fn collect_files_recursive(dir: &Path, rel_prefix: &Path, out: &mut Vec<(PathBuf, PathBuf)>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    let mut paths: Vec<PathBuf> = entries.flatten().map(|e| e.path()).collect();
    paths.sort();
    for p in paths {
        let Some(name) = p.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if p.is_dir() {
            if matches!(name, "perf" | "assert") {
                continue;
            }
            collect_files_recursive(&p, &rel_prefix.join(name), out);
        } else if p.is_file() {
            out.push((rel_prefix.join(name), p));
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
struct BtBlobKey {
    chip: String,
    stepping: String,
    vendor: Option<String>,
    ext: String,
}

fn parse_bt_filename(fname: &str, expected_codename: &str, allowed_chips: &[&str]) -> Option<BtBlobKey> {
    if fname.contains("_DEV") {
        return None;
    }
    let (stem, ext) = fname.rsplit_once('.')?;
    if !matches!(ext, "bin" | "ptb") {
        return None;
    }
    let parts: Vec<&str> = stem.split('_').collect();
    if parts.len() < 4 {
        return None;
    }
    let head = parts[0].to_ascii_lowercase();
    let head_rest = head.strip_prefix("bcm")?;
    if head_rest.len() != 6 {
        return None;
    }
    let chip = &head_rest[..4];
    let stepping = &head_rest[4..6];
    if !chip.bytes().all(|b| b.is_ascii_digit())
        || !stepping.as_bytes()[0].is_ascii_alphabetic()
        || !stepping.as_bytes()[1].is_ascii_digit()
    {
        return None;
    }
    if !allowed_chips.contains(&chip) {
        return None;
    }

    let pcie_idx = parts.iter().position(|&p| p == "PCIE")?;
    let mut bt_idx = pcie_idx + 1;
    if parts.get(bt_idx) == Some(&"macOS") {
        bt_idx += 1;
    }
    if parts.get(bt_idx) == Some(&"Willamette") {
        bt_idx += 1;
    }
    let raw_board = parts.get(bt_idx)?;
    let board_clean = raw_board.trim_end_matches("ES2").to_ascii_lowercase();
    if board_clean != expected_codename {
        return None;
    }

    let mut vendors: Vec<Option<String>> = Vec::new();
    for tok in &parts {
        match *tok {
            "AMKOR" => vendors.push(Some("a".to_string())),
            "MUR" => vendors.push(Some("m".to_string())),
            "USI" => vendors.push(Some("u".to_string())),
            "GEN" => vendors.push(None),
            _ => {}
        }
    }
    if vendors.len() != 1 {
        return None;
    }

    Some(BtBlobKey {
        chip: chip.to_string(),
        stepping: stepping.to_string(),
        vendor: vendors.pop().unwrap(),
        ext: ext.to_string(),
    })
}

/// Inspects `system_fw_root` (`/usr/share/firmware`) for Broadcom Wi-Fi (`C-43{78,87,88}*`)
/// and Bluetooth firmware matching `spec` (`brcm,board-type`, Wi-Fi chips, MTP/Touch Bar/ISP flags).
pub fn discover_native_firmware_for_board(
    system_fw_root: &Path,
    spec: &MacBookSpec,
) -> Option<NativeFirmwarePlan> {
    let codename = spec
        .brcm_board_type
        .strip_prefix("apple,")
        .unwrap_or(spec.board)
        .to_ascii_lowercase();

    let mut wifi_files: Vec<(String, PathBuf, bool)> = Vec::new();
    let mut seen_tar_paths: BTreeSet<String> = BTreeSet::new();
    let mut symlinks: Vec<(String, String)> = Vec::new();

    // Per (chip, rev_lower) track base blobs and base nvram suffixes for SKU symlinks
    #[derive(Default)]
    struct ChipBucket {
        base_exts: BTreeSet<&'static str>,
        nvram_suffixes: Vec<(Option<String>, String)>, // (vendor, suffix_without_ext)
    }
    let mut chip_buckets: BTreeMap<(String, String), ChipBucket> = BTreeMap::new();

    let wifi_root = system_fw_root.join("wifi");
    if let Ok(entries) = std::fs::read_dir(&wifi_root) {
        let mut chip_dirs: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        chip_dirs.sort();

        for chip_dir in chip_dirs {
            let Some(dir_name) = chip_dir.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            let Some((chip, rev_lower)) = parse_wifi_chip_dir_name(dir_name) else {
                continue;
            };
            if !spec.wifi_chips.contains(&chip.as_str()) {
                continue;
            }

            let mut rel_files = Vec::new();
            collect_files_recursive(&chip_dir, Path::new(""), &mut rel_files);

            for (rel_path, full_path) in rel_files {
                let Some(parsed) = parse_wifi_rel_entry(&rel_path) else {
                    continue;
                };
                if !parsed.platform.eq_ignore_ascii_case(&codename) {
                    continue;
                }

                let mut suffix_parts: Vec<String> = Vec::new();
                if let Some(ref m) = parsed.module {
                    suffix_parts.push(m.clone());
                }
                if let Some(ref v) = parsed.vendor {
                    suffix_parts.push(v.clone());
                }
                if let Some(ref minor) = parsed.minor {
                    suffix_parts.push(minor.clone());
                }
                let tail_suffix = suffix_parts.join("-");

                let mut name_parts = vec![spec.brcm_board_type.to_string()];
                if !tail_suffix.is_empty() {
                    name_parts.push(tail_suffix.clone());
                }
                if let Some(ref ant) = parsed.antenna {
                    name_parts.push(ant.clone());
                }
                let tar_path = format!(
                    "brcm/brcmfmac{chip}{rev_lower}-pcie.{}.{}",
                    name_parts.join("-"),
                    parsed.linux_ext
                );

                if !seen_tar_paths.insert(tar_path.clone()) {
                    continue;
                }
                let is_nvram = parsed.linux_ext == "txt";
                wifi_files.push((tar_path, full_path, is_nvram));

                let bucket = chip_buckets
                    .entry((chip.clone(), rev_lower.clone()))
                    .or_default();
                if parsed.antenna.is_none() {
                    if is_nvram {
                        if !tail_suffix.is_empty() {
                            bucket.nvram_suffixes.push((parsed.vendor, tail_suffix));
                        }
                    } else {
                        bucket.base_exts.insert(parsed.linux_ext);
                    }
                }
            }
        }
    }

    // Add antenna SKU symlinks (`X0`, `X2`, `X3`, `ID`, `XX`) + base `.txt` fallback
    for ((chip, rev_lower), bucket) in &chip_buckets {
        let prefix = format!("brcmfmac{chip}{rev_lower}-pcie.{}", spec.brcm_board_type);
        for &sku in ANTENNA_SKUS {
            for &ext in &bucket.base_exts {
                let link_path = format!("brcm/{prefix}-{sku}.{ext}");
                if seen_tar_paths.insert(link_path.clone()) {
                    symlinks.push((link_path, format!("{prefix}.{ext}")));
                }
            }
            for (_, suffix) in &bucket.nvram_suffixes {
                // Linux brcmfmac (`pcie.c:3245` bt[0]) places `<antenna_sku>` at the end:
                // `brcmfmac<chip><rev>-pcie.<board_type>-<module>-<vendor>-<version>-<sku>.txt`.
                let link_path = format!("brcm/{prefix}-{suffix}-{sku}.txt");
                if seen_tar_paths.insert(link_path.clone()) {
                    symlinks.push((link_path, format!("{prefix}-{suffix}.txt")));
                }
            }
        }
        let base_txt = format!("brcm/{prefix}.txt");
        if !seen_tar_paths.contains(&base_txt) && !bucket.nvram_suffixes.is_empty() {
            let preferred = bucket
                .nvram_suffixes
                .iter()
                .find(|(v, _)| v.as_deref() == Some("a"))
                .or_else(|| bucket.nvram_suffixes.first());
            if let Some((_, suffix)) = preferred {
                seen_tar_paths.insert(base_txt.clone());
                symlinks.push((base_txt, format!("{prefix}-{suffix}.txt")));
            }
        }
    }

    // Bluetooth blobs: BCM<chip><stepping>_..._<BoardType>_..._{AMKOR,MUR,USI,GEN}_...{bin,ptb}
    let bt_dir = system_fw_root.join(BT_DIR);
    let mut bt_selected: BTreeMap<BtBlobKey, PathBuf> = BTreeMap::new();
    if let Ok(entries) = std::fs::read_dir(&bt_dir) {
        let mut names: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_file())
            .collect();
        names.sort();

        for path in names {
            let Some(fname) = path.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if let Some(key) = parse_bt_filename(fname, &codename, spec.wifi_chips) {
                // Keep lexicographically latest sorted file for identical key
                bt_selected.insert(key, path);
            }
        }
    }

    let mut bt_files: Vec<(String, PathBuf)> = Vec::new();
    let mut bt_chips_seen: BTreeSet<(String, String)> = BTreeSet::new();
    for (key, path) in &bt_selected {
        bt_chips_seen.insert((key.chip.clone(), key.stepping.clone()));
        let tar_path = match key.vendor {
            Some(ref v) => format!(
                "brcm/brcmbt{}{}-{}-{}.{}",
                key.chip, key.stepping, spec.brcm_board_type, v, key.ext
            ),
            None => format!(
                "brcm/brcmbt{}{}-{}.{}",
                key.chip, key.stepping, spec.brcm_board_type, key.ext
            ),
        };
        seen_tar_paths.insert(tar_path.clone());
        bt_files.push((tar_path, path.clone()));
    }

    // Add vendorless Bluetooth fallback symlinks (`brcmbt<chip><stepping>-<board_type>.{bin,ptb}`)
    for (chip, stepping) in bt_chips_seen {
        let base_stem = format!("brcmbt{chip}{stepping}-{}", spec.brcm_board_type);
        for ext in ["bin", "ptb"] {
            let fallback_tar = format!("brcm/{base_stem}.{ext}");
            if seen_tar_paths.contains(&fallback_tar) {
                continue;
            }
            for vendor_code in ["a", "u", "m"] {
                let candidate = format!("brcm/{base_stem}-{vendor_code}.{ext}");
                if bt_files.iter().any(|(p, _)| p == &candidate) {
                    seen_tar_paths.insert(fallback_tar.clone());
                    symlinks.push((fallback_tar, format!("{base_stem}-{vendor_code}.{ext}")));
                    break;
                }
            }
        }
    }

    if wifi_files.is_empty() && bt_files.is_empty() {
        return None;
    }

    Some(NativeFirmwarePlan {
        board: spec.board.to_string(),
        brcm_board_type: spec.brcm_board_type.to_string(),
        has_touch_bar: spec.has_touch_bar,
        has_mtp_trackpad: spec.has_mtp_trackpad,
        is_imx958_center_stage: spec.is_imx958_center_stage,
        system_root: system_fw_root.to_path_buf(),
        preboot_root: PathBuf::from(MACOS_PREBOOT_ROOT),
        extra_firmware_roots: Vec::new(),
        isp_root: PathBuf::from(MACOS_ISP_AFPP_ROOT),
        camerad_path: PathBuf::from(MACOS_H16_CAMERAD_PATH),
        h13_camerad_path: PathBuf::from(MACOS_H13_CAMERAD_PATH),
        isp_standalone_dirs: MACOS_ISP_SETFILE_DIRS.iter().map(PathBuf::from).collect(),
        wifi_files,
        bt_files,
        symlinks,
    })
}

/// Compatibility wrapper inspecting `system_fw_root` for J616c firmware.
#[allow(dead_code)]
pub fn discover_native_j616c_firmware(system_fw_root: &Path) -> Option<NativeFirmwarePlan> {
    let spec = lookup_board("j616c")?;
    discover_native_firmware_for_board(system_fw_root, spec)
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

/// Builds a deterministic POSIX USTAR `firmware.tar` containing `brcm/...` and `apple/...`
/// files extracted natively from macOS (zero external tools).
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

    // Collect board-specific `apple/` vendor blobs (pure Rust, zero external tools):
    //   1. `apple/tpmtfw-<board>.bin`   — Trackpad MTP HIDF (M2–M4 only; skipped cleanly on M1)
    //   2. `apple/dfrmtfw-<board>.bin`  — Touch Bar Z2FW (`j293` / `j493` only; non-fatal if absent)
    //   3. `apple/isp_*.dat`            — Apple ISP sensor tuning setfile(s) across M1–M4 (`appleh13camerad` / `appleh16camerad`)
    //   4. `apple/ispane-<board>.afpp`  — ANE MLVNR + Face/Body Detection bundle (non-fatal if absent)
    let mut apple_files: Vec<(String, Vec<u8>)> = Vec::new();
    let mut fw_roots: Vec<PathBuf> = plan.extra_firmware_roots.clone();
    fw_roots.push(plan.preboot_root.clone());
    if plan.preboot_root == Path::new(MACOS_PREBOOT_ROOT) {
        fw_roots.push(PathBuf::from(MACOS_STANDALONE_FIRMWARE_ROOT));
        fw_roots.push(plan.system_root.clone());
    }

    let im4p_path = discover_board_multitouch_im4p_in_roots(&fw_roots, &plan.board);
    let im4p_bytes_opt = match im4p_path {
        Some(ref p) => match std::fs::read(p) {
            Ok(b) => Some((p.clone(), b)),
            Err(e) => {
                eprintln!(
                    "warning: failed reading multitouch firmware {}: {e}",
                    p.display()
                );
                None
            }
        },
        None => None,
    };

    if plan.has_mtp_trackpad {
        match &im4p_bytes_opt {
            Some((p, bytes)) => match extract_multitouch_hidf_from_im4p(bytes) {
                Ok(hidf_bin) => {
                    apple_files.push((format!("apple/tpmtfw-{}.bin", plan.board), hidf_bin));
                }
                Err(e) => {
                    eprintln!(
                        "warning: failed converting {} to HIDF trackpad firmware: {e}",
                        p.display()
                    );
                }
            },
            None => {
                eprintln!(
                    "warning: {}_Multitouch.im4p not found under {:?}; trackpad multitouch firmware not staged",
                    plan.board, fw_roots
                );
            }
        }
    }

    if plan.has_touch_bar {
        let mut staged_dfr = false;
        if let Some((_, ref bytes)) = im4p_bytes_opt {
            if let Ok(z2_bin) = extract_touchbar_z2fw_from_im4p(bytes) {
                apple_files.push((format!("apple/dfrmtfw-{}.bin", plan.board), z2_bin));
                staged_dfr = true;
            }
        }
        if !staged_dfr {
            let exclude = im4p_path.as_deref();
            if let Some(dfr_path) = discover_board_dfr_firmware_in_roots(&fw_roots, &plan.board, exclude) {
                match std::fs::read(&dfr_path) {
                    Ok(dfr_bytes) if dfr_bytes.starts_with(b"Z2FW") => {
                        apple_files.push((format!("apple/dfrmtfw-{}.bin", plan.board), dfr_bytes));
                        staged_dfr = true;
                    }
                    Ok(dfr_bytes) => match extract_touchbar_z2fw_from_im4p(&dfr_bytes) {
                        Ok(z2_bin) => {
                            apple_files.push((format!("apple/dfrmtfw-{}.bin", plan.board), z2_bin));
                            staged_dfr = true;
                        }
                        Err(e) => {
                            eprintln!(
                                "warning: failed converting Touch Bar firmware {}: {e}",
                                dfr_path.display()
                            );
                        }
                    },
                    Err(e) => {
                        eprintln!(
                            "warning: failed reading Touch Bar firmware {}: {e}",
                            dfr_path.display()
                        );
                    }
                }
            }
        }
        if !staged_dfr {
            eprintln!(
                "warning: Touch Bar firmware (dfrmtfw-{}.bin) not found in {:?}; continuing without Touch Bar firmware",
                plan.board, fw_roots
            );
        }
    }

    match collect_apple_isp_setfiles(plan) {
        Ok(setfiles) => {
            if setfiles.is_empty() && plan.is_imx958_center_stage {
                eprintln!(
                    "warning: IMX958 ISP setfile (isp_2224_01XX.dat) not found on macOS; camera ISP tuning not staged"
                );
            }
            for (tar_rel, bytes) in setfiles {
                apple_files.push((tar_rel, bytes));
            }
        }
        Err(e) => {
            eprintln!("warning: failed extracting Apple ISP camera setfiles: {e}");
        }
    }

    match discover_board_ispane_afpp(&plan.isp_root, &plan.board) {
        Some(afpp_path) => match std::fs::read(&afpp_path) {
            Ok(afpp_bytes) if !afpp_bytes.is_empty() => {
                apple_files.push((format!("apple/ispane-{}.afpp", plan.board), afpp_bytes));
            }
            Ok(_) => {
                eprintln!(
                    "warning: {} is empty; camera ANE bundle not staged",
                    afpp_path.display()
                );
            }
            Err(e) => {
                eprintln!("warning: failed reading {}: {e}", afpp_path.display());
            }
        },
        None => {
            if plan.is_imx958_center_stage {
                eprintln!(
                    "warning: {} ispane.afpp not found on macOS; camera ANE MLVNR bundle not staged",
                    plan.board
                );
            }
        }
    }

    if !apple_files.is_empty() {
        write_tar_dir(&mut f, "apple/")?;
        for (tar_path, data) in apple_files {
            write_tar_file(&mut f, &tar_path, &data)?;
            count += 1;
        }
    }

    // Two 512-byte zero blocks terminate a POSIX tar archive.
    f.write_all(&[0u8; 1024])?;
    f.sync_all()?;
    Ok(count)
}

fn collect_files_bounded(dir: &Path, max_depth: usize, out: &mut Vec<PathBuf>) {
    if max_depth == 0 {
        return;
    }
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    let mut paths: Vec<PathBuf> = entries.flatten().map(|e| e.path()).collect();
    paths.sort();
    for p in paths {
        if p.is_file() {
            out.push(p);
        } else if p.is_dir() {
            collect_files_bounded(&p, max_depth - 1, out);
        }
    }
}

/// Locates `<Board>_Multitouch.im4p` (case-insensitive) across stub Restore/Preboot and system Preboot roots.
pub fn discover_board_multitouch_im4p_in_roots(roots: &[PathBuf], board: &str) -> Option<PathBuf> {
    let want_lower = format!("{}_multitouch.im4p", board.trim().to_ascii_lowercase());
    for root in roots {
        let mut files = Vec::new();
        collect_files_bounded(root, 5, &mut files);
        for p in files {
            if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
                if name.eq_ignore_ascii_case(&want_lower) {
                    return Some(p);
                }
            }
        }
    }
    None
}

/// Locates macOS Preboot's `<Board>_Multitouch.im4p` (case-insensitive) for local
/// trackpad/Touch Bar firmware extraction.
#[allow(dead_code)]
pub fn discover_board_multitouch_im4p(preboot_root: &Path, board: &str) -> Option<PathBuf> {
    discover_board_multitouch_im4p_in_roots(&[preboot_root.to_path_buf()], board)
}

/// Discovers `DFR*` / `dfrmtfw` / `TouchBar` / `C1FB*` Touch Bar firmware across Restore/Preboot roots
/// (handling both M1 `j293` and M2 `j493` dual MTP + Touch Bar layouts).
pub fn discover_board_dfr_firmware_in_roots(
    roots: &[PathBuf],
    board: &str,
    exclude: Option<&Path>,
) -> Option<PathBuf> {
    let board_lower = board.trim().to_ascii_lowercase();
    let mut named_candidates: Vec<PathBuf> = Vec::new();
    let mut im4p_fallbacks: Vec<PathBuf> = Vec::new();

    for root in roots {
        let mut files = Vec::new();
        collect_files_bounded(root, 5, &mut files);
        for p in files {
            if exclude.map(|ex| ex == p.as_path()).unwrap_or(false) {
                continue;
            }
            let Some(name) = p.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            let lower = name.to_ascii_lowercase();
            if lower.contains("dfr") || lower.contains("dfrmtfw") || lower.contains("touchbar") {
                named_candidates.push(p);
            } else if lower.ends_with(".im4p") {
                im4p_fallbacks.push(p);
            }
        }
    }

    named_candidates.sort();
    if let Some(board_match) = named_candidates
        .iter()
        .find(|p| {
            p.file_name()
                .and_then(|s| s.to_str())
                .map(|n| n.to_ascii_lowercase().contains(&board_lower))
                .unwrap_or(false)
        })
        .cloned()
    {
        return Some(board_match);
    }
    if let Some(first_named) = named_candidates.into_iter().next() {
        return Some(first_named);
    }

    // Fallback: inspect remaining `.im4p` payloads (e.g. Touch Bar IM4P under Restore/Firmware) for `<key>C1FB`
    for p in im4p_fallbacks {
        let name_matches_board = p
            .file_name()
            .and_then(|s| s.to_str())
            .map(|n| n.to_ascii_lowercase().contains(&board_lower))
            .unwrap_or(false);
        if let Ok(bytes) = std::fs::read(&p) {
            if bytes.windows(9).any(|w| w == b"<key>C1FB") {
                if name_matches_board {
                    return Some(p);
                }
                return Some(p);
            }
        }
    }
    None
}

/// Discovers `DFR*` / `dfrmtfw` Touch Bar firmware in Preboot if present.
#[allow(dead_code)]
pub fn discover_board_dfr_firmware(preboot_root: &Path, board: &str) -> Option<PathBuf> {
    discover_board_dfr_firmware_in_roots(&[preboot_root.to_path_buf()], board, None)
}

/// Complete Apple ISP camera sensor tuning setfile catalog matching `linux-aurora`
/// `drivers/media/platform/apple/isp/isp-cam.c:48-106` across M1–M4 MacBooks.
pub const APPLE_ISP_SETFILES: &[(u32, usize, &str)] = &[
    (0x1820_0103, 0x442c, "apple/isp_1820_01XX.dat"),
    (0x1822_0201, 0x442c, "apple/isp_1822_02XX.dat"),
    (0x5221_0211, 0x4870, "apple/isp_5221_02XX.dat"),
    (0x9251_0208, 0xa5ec, "apple/isp_9251_02XX.dat"),
    (0x4820_0107, 0x9324, "apple/isp_4820_01XX.dat"),
    (0x4820_0206, 0x9324, "apple/isp_4820_02XX.dat"),
    (0x8720_0103, 0x36ac, "apple/isp_8720_01XX.dat"),
    (0x8723_0101, 0x361c, "apple/isp_8723_01XX.dat"),
    (0x3820_0108, 0xfdb0, "apple/isp_3820_01XX.dat"),
    (0x3820_0205, 0xfdb0, "apple/isp_3820_02XX.dat"),
    (0x3820_1104, 0xfdb0, "apple/isp_3820_11XX.dat"),
    (0x3820_1204, 0xfdb0, "apple/isp_3820_12XX.dat"),
    (0x9720_0102, 0x92c8, "apple/isp_9720_01XX.dat"),
    (0x9721_0102, 0x9818, "apple/isp_9721_01XX.dat"),
    (0x9723_0101, 0x92c8, "apple/isp_9723_01XX.dat"),
    (0x2520_0102, 0xa444, "apple/isp_2520_01XX.dat"),
    (0x7820_0109, 0xb268, "apple/isp_7820_01XX.dat"),
    (0x7820_0206, 0xb268, "apple/isp_7820_02XX.dat"),
    (0x3921_0102, 0x89b0, "apple/isp_3921_01XX.dat"),
    (0x2820_0108, 0xa198, "apple/isp_2820_01XX.dat"),
    (0x2820_0205, 0xa198, "apple/isp_2820_02XX.dat"),
    (0x2820_0305, 0xa198, "apple/isp_2820_03XX.dat"),
    (0x2820_0405, 0xa198, "apple/isp_2820_04XX.dat"),
    (0x1921_0106, 0xad40, "apple/isp_1921_01XX.dat"),
    (0x1922_0201, 0xad40, "apple/isp_1922_02XX.dat"),
    (0x1925_0306, 0xcbc0, "apple/isp_1925_03XX.dat"),
    (0x7920_0109, 0xad2c, "apple/isp_7920_01XX.dat"),
    (0x7920_0205, 0xad2c, "apple/isp_7920_02XX.dat"),
    (0x7921_0104, 0xad90, "apple/isp_7921_01XX.dat"),
    (0x4920_0108, 0x9324, "apple/isp_4920_01XX.dat"),
    (0x4920_0204, 0x9324, "apple/isp_4920_02XX.dat"),
    (0x2921_0107, 0xed6c, "apple/isp_2921_01XX.dat"),
    (0x2921_0202, 0xed6c, "apple/isp_2921_02XX.dat"),
    (0x2922_0201, 0xed6c, "apple/isp_2922_02XX.dat"),
    (0x3622_0111, 0x100d4, "apple/isp_3622_01XX.dat"),
    (0x7721_0106, 0x936c, "apple/isp_7721_01XX.dat"),
    (0x7722_0106, 0xac20, "apple/isp_7722_01XX.dat"),
    (0x4721_0107, 0x936c, "apple/isp_4721_01XX.dat"),
    (0x4722_0109, 0x9218, "apple/isp_4722_01XX.dat"),
    (0x2022_0107, 0xa198, "apple/isp_2022_01XX.dat"),
    (0x3721_0106, 0xfdf8, "apple/isp_3721_01XX.dat"),
    (0x3721_1106, 0xfe14, "apple/isp_3721_11XX.dat"),
    (0x3722_0104, 0xfca4, "apple/isp_3722_01XX.dat"),
    (0x3723_0106, 0xfca4, "apple/isp_3723_01XX.dat"),
    (0x2123_0101, 0xed54, "apple/isp_2123_01XX.dat"),
    (0x7622_0112, 0x247f8, "apple/isp_7622_01XX.dat"),
    (0x7523_0107, 0x247f8, "apple/isp_7523_01XX.dat"),
    (0x2224_0106, 0x6ff4, "apple/isp_2224_01XX.dat"),
    (0x6221_0102, 0x1b80, "apple/isp_6221_01XX.dat"),
    (0x6222_0102, 0x1b80, "apple/isp_6222_01XX.dat"),
];

/// Exact IMX958 (`0x22240106`, platform `0x5`) M4 ISP setfile magic and length (`0x6ff4`).
#[allow(dead_code)]
pub const IMX958_SETFILE_MAGIC: [u8; 4] = [0x22, 0x24, 0x01, 0x06];
#[allow(dead_code)]
pub const IMX958_SETFILE_LEN: usize = 0x6ff4;

/// Extracts a single ISP sensor tuning setfile `(magic_be, expected_len)` from a raw
/// `appleh13camerad` / `appleh16camerad` Mach-O binary image.
pub fn extract_isp_setfile_from_bytes(
    camerad: &[u8],
    magic_be: u32,
    expected_len: usize,
) -> Option<Vec<u8>> {
    let magic = magic_be.to_be_bytes();
    let mut pos = 0usize;
    while pos + expected_len <= camerad.len() {
        let rel = camerad[pos..].windows(4).position(|w| w == magic)?;
        let off = pos + rel;
        if off + expected_len > camerad.len() {
            return None;
        }
        let candidate = &camerad[off..off + expected_len];
        // Validate TLV section marker (`0xc001`..`0xc00f` in big- or little-endian) is present
        let has_tlv = candidate.windows(2).any(|w| {
            (w[0] == 0xc0 && (0x01..=0x0f).contains(&w[1]))
                || (w[1] == 0xc0 && (0x01..=0x0f).contains(&w[0]))
        });
        if has_tlv {
            return Some(candidate.to_vec());
        }
        pos = off + 4;
    }
    None
}

/// Extracts the IMX958 (`0x22240106`, `28,660` bytes) ISP sensor tuning setfile
/// from a raw `appleh16camerad` binary image (never `0x22260101`).
#[allow(dead_code)]
pub fn extract_isp_2224_setfile_from_bytes(camerad: &[u8]) -> Option<Vec<u8>> {
    extract_isp_setfile_from_bytes(camerad, 0x2224_0106, IMX958_SETFILE_LEN)
}

/// Collects Apple ISP camera tuning setfiles (`apple/isp_*.dat`) across M1–M4 from
/// standalone firmware directories or `/usr/sbin/appleh13camerad` + `/usr/sbin/appleh16camerad`.
fn collect_apple_isp_setfiles(plan: &NativeFirmwarePlan) -> Result<Vec<(String, Vec<u8>)>> {
    let mut found: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let use_host_defaults = plan.camerad_path == Path::new(MACOS_H16_CAMERAD_PATH);

    let standalone_dirs: &[PathBuf] = if use_host_defaults {
        &plan.isp_standalone_dirs
    } else {
        &[]
    };
    for dir in standalone_dirs {
        for &(magic_be, expected_len, tar_rel) in APPLE_ISP_SETFILES {
            if found.contains_key(tar_rel) {
                continue;
            }
            let Some(fname) = Path::new(tar_rel).file_name() else {
                continue;
            };
            let p = dir.join(fname);
            if p.is_file() {
                let bytes = std::fs::read(&p)
                    .with_context(|| format!("failed reading {}", p.display()))?;
                if bytes.len() == expected_len && bytes.starts_with(&magic_be.to_be_bytes()) {
                    found.insert(tar_rel.to_string(), bytes);
                }
            }
        }
    }

    let mut camerad_candidates = vec![plan.camerad_path.clone()];
    if use_host_defaults || plan.h13_camerad_path != Path::new(MACOS_H13_CAMERAD_PATH) {
        if !camerad_candidates.contains(&plan.h13_camerad_path) {
            camerad_candidates.push(plan.h13_camerad_path.clone());
        }
    }

    for cpath in camerad_candidates {
        if !cpath.is_file() {
            continue;
        }
        let camerad = std::fs::read(&cpath)
            .with_context(|| format!("failed reading {}", cpath.display()))?;
        for &(magic_be, expected_len, tar_rel) in APPLE_ISP_SETFILES {
            if found.contains_key(tar_rel) {
                continue;
            }
            if let Some(blob) = extract_isp_setfile_from_bytes(&camerad, magic_be, expected_len) {
                found.insert(tar_rel.to_string(), blob);
            }
        }
    }

    Ok(found.into_iter().collect())
}

/// Locates a board's ANE MLVNR + Face/Body Detection bundle (`ispane.afpp`) on macOS.
pub fn discover_board_ispane_afpp(isp_root: &Path, board: &str) -> Option<PathBuf> {
    let b = board.trim().to_ascii_lowercase();
    let candidates = [
        isp_root.join(&b).join("ispane.afpp"),
        PathBuf::from(format!("/usr/share/firmware/ispane/ispane-{b}.afpp")),
        PathBuf::from(format!("/usr/standalone/firmware/ispane/ispane-{b}.afpp")),
    ];
    for p in candidates {
        if p.is_file() {
            return Some(p);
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

fn parse_im4p_top_dict(im4p: &[u8]) -> Result<Vec<(String, MtVal)>> {
    let start = im4p
        .windows(6)
        .position(|w| w == b"<dict>")
        .context("IM4P missing <dict> XML plist payload")?;
    let mut xml = &im4p[start..];
    while xml.last() == Some(&0) {
        xml = &xml[..xml.len() - 1];
    }
    let xml_str = std::str::from_utf8(xml).context("IM4P XML payload is not UTF-8/ASCII")?;

    let mut idmap = HashMap::<String, MtVal>::new();
    let mut pos = 0usize;
    let root = parse_xml_val(xml_str, &mut pos, &mut idmap)?;

    let MtVal::Dict(top) = root else {
        bail!("Multitouch XML root is not <dict>");
    };
    Ok(top)
}

/// Pure-Rust converter from Apple `<Board>_Multitouch.im4p` (`C1FD*` XML plist with `ID`/`IDREF`)
/// to Linux `dockchannel-hid` `HIDF` binary format (`apple/tpmtfw-<board>.bin`), matching
/// `asahi_firmware/multitouch.py`'s `plist_to_bin_trackpad`.
pub fn extract_multitouch_hidf_from_im4p(im4p: &[u8]) -> Result<Vec<u8>> {
    let top = parse_im4p_top_dict(im4p)?;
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

/// Pure-Rust converter from Apple `<Board>_Multitouch.im4p` (`C1FB*` Touch Bar section)
/// to Linux `apple_z2` `Z2FW` binary format (`apple/dfrmtfw-<board>.bin`), matching
/// `asahi_firmware/multitouch.py`'s `plist_to_bin_touchbar`.
pub fn extract_touchbar_z2fw_from_im4p(im4p: &[u8]) -> Result<Vec<u8>> {
    const LOAD_COMMAND_INIT_PAYLOAD: u32 = 0;
    const LOAD_COMMAND_SEND_BLOB: u32 = 1;
    const LOAD_COMMAND_SEND_CALIBRATION: u32 = 2;

    let top = parse_im4p_top_dict(im4p)?;
    let touchbar_val = top
        .into_iter()
        .find(|(k, _)| k.starts_with("C1FB"))
        .map(|(_, v)| v)
        .context("Multitouch plist missing C1FB* Touch Bar key")?;
    let MtVal::Array(items) = touchbar_val else {
        bail!("Touch Bar C1FB* entry is not <array>");
    };

    fn dict_get<'a>(d: &'a [(String, MtVal)], key: &str) -> Option<&'a MtVal> {
        d.iter().find(|(k, _)| k == key).map(|(_, v)| v)
    }

    let mut out = Vec::new();
    out.extend_from_slice(b"Z2FW");
    out.extend_from_slice(&1u32.to_le_bytes());

    for item in &items {
        let MtVal::Dict(ref d) = item else { continue };
        if matches!(dict_get(d, "Type"), Some(MtVal::Str(s)) if s == "Config") {
            let Some(MtVal::Dict(ref cfg)) = dict_get(d, "Config") else {
                bail!("Touch Bar Config entry missing Config dict");
            };
            let Some(MtVal::Dict(ref spi_cfg)) = dict_get(cfg, "SPI Config") else {
                bail!("Touch Bar Config entry missing SPI Config dict");
            };
            let Some(MtVal::Bytes(ref init)) = dict_get(spi_cfg, "Init Payload") else {
                bail!("Touch Bar SPI Config missing Init Payload bytes");
            };
            out.extend_from_slice(&LOAD_COMMAND_INIT_PAYLOAD.to_le_bytes());
            out.extend_from_slice(&(init.len() as u32).to_le_bytes());
            out.extend_from_slice(init);
            let rem = init.len() % 4;
            if rem != 0 {
                out.resize(out.len() + (4 - rem), 0);
            }
        }
    }

    for item in &items {
        let MtVal::Dict(ref d) = item else { continue };
        let Some(MtVal::Str(ref ty)) = dict_get(d, "Type") else {
            continue;
        };
        let mut pkt_len = 0usize;
        match ty.as_str() {
            "Binary" => {
                let Some(MtVal::Bytes(ref payload)) = dict_get(d, "Payload") else {
                    bail!("Touch Bar Binary entry missing Payload");
                };
                let Some(MtVal::Int(addr)) = dict_get(d, "Address") else {
                    bail!("Touch Bar Binary entry missing Address");
                };
                pkt_len = 14 + payload.len();
                out.extend_from_slice(&LOAD_COMMAND_SEND_BLOB.to_le_bytes());
                out.extend_from_slice(&(pkt_len as u32).to_le_bytes());
                let mut hdr = Vec::with_capacity(8);
                hdr.extend_from_slice(&0x3001u16.to_le_bytes());
                hdr.extend_from_slice(&(((payload.len() + 3) / 4) as u16).to_le_bytes());
                hdr.extend_from_slice(&(*addr as u32).to_le_bytes());
                let hdr_sum: u16 = hdr[2..].iter().map(|&b| b as u16).sum();
                out.extend_from_slice(&hdr);
                out.extend_from_slice(&hdr_sum.to_le_bytes());
                out.extend_from_slice(payload);
                let payload_sum: u32 = payload.iter().map(|&b| b as u32).sum();
                out.extend_from_slice(&payload_sum.to_le_bytes());
            }
            "Property" => {
                let Some(MtVal::Int(addr)) = dict_get(d, "Address") else {
                    bail!("Touch Bar Property entry missing Address");
                };
                out.extend_from_slice(&LOAD_COMMAND_SEND_CALIBRATION.to_le_bytes());
                out.extend_from_slice(&(*addr as u32).to_le_bytes());
            }
            "RequestCalibration" => {
                pkt_len = 2;
                out.extend_from_slice(&LOAD_COMMAND_SEND_BLOB.to_le_bytes());
                out.extend_from_slice(&(pkt_len as u32).to_le_bytes());
                out.extend_from_slice(&0x1f01u16.to_le_bytes());
            }
            "ReadModifyWrite" => {
                let Some(MtVal::Int(addr)) = dict_get(d, "Address") else {
                    bail!("Touch Bar ReadModifyWrite missing Address");
                };
                let Some(MtVal::Int(mask)) = dict_get(d, "Mask") else {
                    bail!("Touch Bar ReadModifyWrite missing Mask");
                };
                let Some(MtVal::Int(val)) = dict_get(d, "Value") else {
                    bail!("Touch Bar ReadModifyWrite missing Value");
                };
                pkt_len = 16;
                out.extend_from_slice(&LOAD_COMMAND_SEND_BLOB.to_le_bytes());
                out.extend_from_slice(&(pkt_len as u32).to_le_bytes());
                let mut data = Vec::with_capacity(14);
                data.extend_from_slice(&0x1e33u16.to_le_bytes());
                data.extend_from_slice(&(*addr as u32).to_le_bytes());
                data.extend_from_slice(&(*mask as u32).to_le_bytes());
                data.extend_from_slice(&(*val as u32).to_le_bytes());
                let csum: u16 = data[2..].iter().map(|&b| b as u16).sum();
                out.extend_from_slice(&data);
                out.extend_from_slice(&csum.to_le_bytes());
            }
            _ => {}
        }
        let rem = pkt_len % 4;
        if rem != 0 {
            out.resize(out.len() + (4 - rem), 0);
        }
    }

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
    idmap: &mut HashMap<String, MtVal>,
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

/// Stages firmware for `spec` into `<esp_mount>/os-firstboot/`:
/// - Priority 1–2: copies `vendorfw/firmware.tar` (or `asahi/all_firmware.tar.gz`) if found.
/// - Priority 3: natively extracts Wi-Fi, Bluetooth, Trackpad/Touch Bar, and ISP/ANE firmware
///   for `spec` from macOS into `<esp_mount>/os-firstboot/firmware.tar`.
pub fn stage_local_firmware_for_board(
    search_roots: &[PathBuf],
    esp_mount: &Path,
    spec: &MacBookSpec,
    dry_run: bool,
) -> Result<Option<(String, PathBuf)>> {
    stage_local_firmware_for_board_with_roots(search_roots, &[], esp_mount, spec, dry_run)
}

/// Stages firmware for `spec` into `<esp_mount>/os-firstboot/`, searching `extra_firmware_roots`
/// (e.g. the newly created macOS 27.2.1 stub's Preboot / Restore Firmware tree) alongside
/// `/System/Volumes/Preboot` so `<Board>_Multitouch.im4p` and Touch Bar firmware are guaranteed
/// to be found even on clean factory Macs without prior OTA staging.
pub fn stage_local_firmware_for_board_with_roots(
    search_roots: &[PathBuf],
    extra_firmware_roots: &[PathBuf],
    esp_mount: &Path,
    spec: &MacBookSpec,
    dry_run: bool,
) -> Result<Option<(String, PathBuf)>> {
    let Some(source) =
        discover_firmware_source_for_board(search_roots, Path::new(MACOS_SYSTEM_FIRMWARE_ROOT), spec)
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
        FirmwareSource::NativeMacOs(mut plan) => {
            for r in extra_firmware_roots {
                if !plan.extra_firmware_roots.contains(r) {
                    plan.extra_firmware_roots.push(r.clone());
                }
            }
            let dest_path = dest_dir.join("firmware.tar");
            if !dry_run {
                build_native_firmware_tar(&plan, &dest_path)?;
            }
            Ok(Some((
                format!(
                    "native:{}:board={},wifi={},bt={}",
                    plan.system_root.display(),
                    plan.board,
                    plan.wifi_files.len(),
                    plan.bt_files.len()
                ),
                dest_path,
            )))
        }
    }
}

/// Compatibility helper defaulting to `j616c` when no board spec is provided.
#[allow(dead_code)]
pub fn stage_local_firmware(
    search_roots: &[PathBuf],
    esp_mount: &Path,
    dry_run: bool,
) -> Result<Option<(String, PathBuf)>> {
    let spec = lookup_board("j616c").context("j616c missing from catalog")?;
    stage_local_firmware_for_board(search_roots, esp_mount, spec, dry_run)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn list_tar_names(tar_bytes: &[u8]) -> Vec<(String, u8, String)> {
        let mut out = Vec::new();
        let mut off = 0usize;
        while off + 512 <= tar_bytes.len() {
            let hdr = &tar_bytes[off..off + 512];
            if hdr.iter().all(|&b| b == 0) {
                break;
            }
            let name_end = hdr[0..100].iter().position(|&b| b == 0).unwrap_or(100);
            let name = String::from_utf8_lossy(&hdr[0..name_end]).into_owned();
            let typeflag = hdr[156];
            let link_end = hdr[157..257].iter().position(|&b| b == 0).unwrap_or(100);
            let linkname = String::from_utf8_lossy(&hdr[157..157 + link_end]).into_owned();
            let size_end = hdr[124..136].iter().position(|&b| b == 0 || b == b' ').unwrap_or(11);
            let size_str = String::from_utf8_lossy(&hdr[124..124 + size_end]);
            let size = usize::from_str_radix(size_str.trim(), 8).unwrap_or(0);
            out.push((name, typeflag, linkname));
            off += 512;
            if typeflag == b'0' && size > 0 {
                off += ((size + 511) / 512) * 512;
            }
        }
        out
    }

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
        let wifi = tmp.join("wifi/C-4388__s-C2");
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
        let FirmwareSource::NativeMacOs(mut plan) = src else {
            panic!("expected NativeMacOs");
        };
        // Isolate from host filesystem during test
        plan.preboot_root = tmp.join("empty-preboot");
        plan.isp_root = tmp.join("empty-isp");
        plan.camerad_path = tmp.join("missing-camerad");

        assert_eq!(plan.wifi_files.len(), 5);
        assert_eq!(plan.bt_files.len(), 4);
        assert_eq!(plan.symlinks.len(), 28); // 5 SKUs * 5 + base .txt + 2 vendorless BT symlinks

        let out_tar = tmp.join("firmware.tar");
        let entries = build_native_firmware_tar(&plan, &out_tar).unwrap();
        assert_eq!(entries, 37);

        let tar_bytes = std::fs::read(&out_tar).unwrap();
        assert_eq!(tar_bytes.len() % 512, 0);
        // Verify USTAR magic in first header
        assert_eq!(&tar_bytes[257..263], b"ustar\0");

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn extracts_m1_m2_and_touchbar_firmware_without_m4_camera_errors() {
        let tmp = std::env::temp_dir().join(format!("os-install-m1-m2-fw-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);

        // M1 j293 (BCM4378 apple,honshu + Touch Bar C1FB* in J293_Multitouch.im4p, no MTP)
        let fw_root = tmp.join("fw");
        let wifi_dir = fw_root.join("wifi/C-4378__s-B1");
        let bt_dir = fw_root.join("bluetooth");
        let preboot_vg = tmp.join("preboot/VGID-1/restore/Firmware");
        std::fs::create_dir_all(&wifi_dir).unwrap();
        std::fs::create_dir_all(&bt_dir).unwrap();
        std::fs::create_dir_all(&preboot_vg).unwrap();

        std::fs::write(wifi_dir.join("honshu.trx"), b"HONSHU_TRX").unwrap();
        std::fs::write(wifi_dir.join("P-honshu_M-RASP_V-m__m-6.11.txt"), b"ccode=XZ\n").unwrap();
        std::fs::write(
            bt_dir.join("BCM4378B1_20.1_PCIE_Honshu_MUR_2024.bin"),
            b"BT_HONSHU_BIN",
        )
        .unwrap();
        std::fs::write(
            bt_dir.join("BCM4378B1_20.1_PCIE_Honshu_MUR_2024.ptb"),
            b"BT_HONSHU_PTB",
        )
        .unwrap();

        let z2_im4p = br#"IM4Pmtfw<dict>
  <key>C1FB00</key>
  <array>
    <dict>
      <key>Type</key><string>Config</string>
      <key>Config</key><dict>
        <key>SPI Config</key><dict>
          <key>Init Payload</key><data>AQIDBA==</data>
        </dict>
      </dict>
    </dict>
    <dict>
      <key>Type</key><string>Binary</string>
      <key>Address</key><integer>0x1000</integer>
      <key>Payload</key><data>AAAA</data>
    </dict>
    <dict>
      <key>Type</key><string>Property</string>
      <key>Address</key><integer>0x123456</integer>
    </dict>
  </array>
</dict>"#;
        std::fs::write(preboot_vg.join("J293_Multitouch.im4p"), z2_im4p).unwrap();

        let j293_spec = lookup_board("j293").unwrap();
        let FirmwareSource::NativeMacOs(mut plan) =
            discover_firmware_source_for_board(&[], &fw_root, j293_spec).unwrap()
        else {
            panic!("expected NativeMacOs for j293");
        };
        plan.preboot_root = tmp.join("preboot");
        plan.isp_root = tmp.join("isp-missing");
        plan.camerad_path = tmp.join("camerad-missing");

        let out_tar = tmp.join("j293.tar");
        build_native_firmware_tar(&plan, &out_tar).unwrap();
        let names = list_tar_names(&std::fs::read(&out_tar).unwrap());

        assert!(names.iter().any(|(n, _, _)| n == "brcm/brcmfmac4378b1-pcie.apple,honshu.bin"));
        assert!(names.iter().any(|(n, _, _)| n == "brcm/brcmfmac4378b1-pcie.apple,honshu-XX.bin"));
        assert!(names.iter().any(|(n, _, _)| n == "brcm/brcmbt4378b1-apple,honshu-m.bin"));
        assert!(names.iter().any(|(n, _, _)| n == "brcm/brcmbt4378b1-apple,honshu.bin"));
        assert!(names.iter().any(|(n, _, _)| n == "apple/dfrmtfw-j293.bin"));
        assert!(!names.iter().any(|(n, _, _)| n == "apple/tpmtfw-j293.bin"));
        assert!(!names.iter().any(|(n, _, _)| n == "apple/isp_2224_01XX.dat"));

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

    #[test]
    fn brcmfmac_nvram_txt_places_sku_last_and_carves_h13_plus_h16_isp_setfiles() {
        let tmp =
            std::env::temp_dir().join(format!("os-install-brcm-isp-m1-m4-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);

        // Simulate M1 Pro j314s (BCM4387 C-4387__s-C2, apple,maldives) + synthetic h13 & h16 camerad
        let fw_root = tmp.join("fw");
        let wifi_dir = fw_root.join("wifi/C-4387__s-C2");
        let bt_dir = fw_root.join("bluetooth");
        std::fs::create_dir_all(&wifi_dir).unwrap();
        std::fs::create_dir_all(&bt_dir).unwrap();
        std::fs::write(wifi_dir.join("maldives.trx"), b"MALDIVES_TRX").unwrap();
        std::fs::write(wifi_dir.join("maldives.clmb"), b"MALDIVES_CLM").unwrap();
        std::fs::write(wifi_dir.join("maldives.txcb"), b"MALDIVES_TXCAP").unwrap();
        std::fs::write(
            wifi_dir.join("P-maldives_M-HRPN_V-m__m-7.7.txt"),
            b"sromrev=11\nccode=XZ\n",
        )
        .unwrap();
        std::fs::write(
            bt_dir.join("BCM4387C2_21.1_PCIE_Maldives_MUR_2025.bin"),
            b"BT_MALDIVES_BIN",
        )
        .unwrap();

        // Synthetic appleh13camerad containing M1 13" MBP 0x1820_0103 (0x442c) + M1 Pro 0x1921_0106 (0xad40)
        let mut h13 = vec![0u8; 0x20000];
        h13[0x1000..0x1004].copy_from_slice(&0x1820_0103u32.to_be_bytes());
        h13[0x1020..0x1022].copy_from_slice(&[0xc0, 0x02]);
        h13[0x8000..0x8004].copy_from_slice(&0x1921_0106u32.to_be_bytes());
        h13[0x8040..0x8042].copy_from_slice(&[0xc0, 0x05]);
        let h13_path = tmp.join("appleh13camerad");
        std::fs::write(&h13_path, &h13).unwrap();

        // Synthetic appleh16camerad containing M4 0x2224_0106 (0x6ff4)
        let mut h16 = vec![0u8; 0x10000];
        h16[0x1000..0x1004].copy_from_slice(&0x2224_0106u32.to_be_bytes());
        h16[0x1050..0x1052].copy_from_slice(&[0xc0, 0x03]);
        let h16_path = tmp.join("appleh16camerad");
        std::fs::write(&h16_path, &h16).unwrap();

        let j314s_spec = lookup_board("j314s").unwrap();
        let FirmwareSource::NativeMacOs(mut plan) =
            discover_firmware_source_for_board(&[], &fw_root, j314s_spec).unwrap()
        else {
            panic!("expected NativeMacOs for j314s");
        };
        plan.preboot_root = tmp.join("empty-preboot");
        plan.isp_root = tmp.join("empty-isp");
        plan.camerad_path = h16_path;
        plan.h13_camerad_path = h13_path;

        let out_tar = tmp.join("j314s.tar");
        build_native_firmware_tar(&plan, &out_tar).unwrap();
        let names = list_tar_names(&std::fs::read(&out_tar).unwrap());

        // Linux brcmfmac/pcie.c:3245 requires `<board_type>-<module>-<vendor>-<version>-<sku>.txt` (bt[0])
        assert!(
            names.iter().any(|(n, t, l)| {
                n == "brcm/brcmfmac4387c2-pcie.apple,maldives-HRPN-m-7.7-X0.txt"
                    && *t == b'2'
                    && l == "brcmfmac4387c2-pcie.apple,maldives-HRPN-m-7.7.txt"
            }),
            "missing Linux bt[0] SKU-suffixed NVRAM .txt symlink"
        );
        // Never emit inverted `-<sku>-<module>` .txt symlink!
        assert!(
            !names
                .iter()
                .any(|(n, _, _)| n == "brcm/brcmfmac4387c2-pcie.apple,maldives-X0-HRPN-m-7.7.txt"),
            "inverted SKU-before-module NVRAM .txt symlink must not exist"
        );
        // Binary .bin/.clm_blob/.txcap_blob keep `<board_type>-<sku>.bin` (bt[4])
        assert!(names
            .iter()
            .any(|(n, _, _)| n == "brcm/brcmfmac4387c2-pcie.apple,maldives-X0.bin"));

        // Both M1/M1 Pro (h13) and M4 (h16) ISP setfiles carved cleanly
        assert!(names.iter().any(|(n, _, _)| n == "apple/isp_1820_01XX.dat"));
        assert!(names.iter().any(|(n, _, _)| n == "apple/isp_1921_01XX.dat"));
        assert!(names.iter().any(|(n, _, _)| n == "apple/isp_2224_01XX.dat"));

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn clean_mac_stub_restore_roots_extract_dual_mtp_and_touchbar_on_j493() {
        let tmp =
            std::env::temp_dir().join(format!("os-install-j493-stub-roots-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);

        // System Preboot is empty (clean factory Mac without OTA cache), while newly created
        // stub's Restore/Firmware holds both J493_Multitouch.im4p (C1FD trackpad) and DFR Touch Bar IM4P (C1FB)!
        let empty_preboot = tmp.join("empty-system-preboot");
        let stub_restore = tmp.join("stub/Restore/Firmware");
        std::fs::create_dir_all(&empty_preboot).unwrap();
        std::fs::create_dir_all(&stub_restore).unwrap();

        let mtp_im4p = br#"IM4Pmtfw<dict>
  <key>C1FD00</key>
  <array>
    <dict>
      <key>Type</key><string>Config</string>
      <key>Config</key><dict>
        <key>Interface Config</key>
        <array>
          <dict>
            <key>HIDRecorder Descriptor</key><data>AQ==</data>
            <key>bInterfaceNumber</key><integer>1</integer>
          </dict>
          <dict>
            <key>bInterfaceNumber</key><integer>2</integer>
          </dict>
        </array>
      </dict>
    </dict>
  </array>
</dict>"#;
        let dfr_im4p = br#"IM4Pdfrf<dict>
  <key>C1FB00</key>
  <array>
    <dict>
      <key>Type</key><string>Config</string>
      <key>Config</key><dict>
        <key>SPI Config</key><dict>
          <key>Init Payload</key><data>AQIDBA==</data>
        </dict>
      </dict>
    </dict>
  </array>
</dict>"#;
        std::fs::write(stub_restore.join("J493_Multitouch.im4p"), mtp_im4p).unwrap();
        std::fs::write(stub_restore.join("J493_DFR_TouchBar.im4p"), dfr_im4p).unwrap();

        assert!(discover_board_multitouch_im4p(&empty_preboot, "j493").is_none());
        assert!(discover_board_dfr_firmware(&empty_preboot, "j493").is_none());

        let fw_root = tmp.join("fw");
        let wifi_dir = fw_root.join("wifi/C-4378__s-B1");
        std::fs::create_dir_all(&wifi_dir).unwrap();
        std::fs::write(wifi_dir.join("kyushu.trx"), b"KYUSHU_TRX").unwrap();

        let j493_spec = lookup_board("j493").unwrap();
        let FirmwareSource::NativeMacOs(mut plan) =
            discover_firmware_source_for_board(&[], &fw_root, j493_spec).unwrap()
        else {
            panic!("expected NativeMacOs for j493");
        };
        plan.preboot_root = empty_preboot;
        plan.extra_firmware_roots = vec![tmp.join("stub/Restore")];
        plan.isp_root = tmp.join("empty-isp");
        plan.camerad_path = tmp.join("missing-h16");
        plan.h13_camerad_path = tmp.join("missing-h13");

        let out_tar = tmp.join("j493.tar");
        build_native_firmware_tar(&plan, &out_tar).unwrap();
        let names = list_tar_names(&std::fs::read(&out_tar).unwrap());

        assert!(
            names.iter().any(|(n, _, _)| n == "apple/tpmtfw-j493.bin"),
            "j493 must extract dockchannel-hid trackpad firmware from stub Restore root"
        );
        assert!(
            names.iter().any(|(n, _, _)| n == "apple/dfrmtfw-j493.bin"),
            "j493 must also extract Touch Bar Z2FW firmware alongside trackpad firmware"
        );

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
