use std::collections::{BTreeMap, HashSet};
use std::io::Write;
use std::os::unix::fs::FileExt;
use std::path::Path;

use crate::error::{CoreError, Result};
use crate::hardware::uses_execute_window;

/// Standard `STACKBOT` marker offset in legacy Stage 1 `m1n1.macho`.
pub const STACKBOT_OFFSET: usize = 0x17fff8;

/// Standard legacy Stage 1 config payload offset (`STACKBOT + 8`).
pub const STAGE1_CONFIG_OFFSET: usize = STACKBOT_OFFSET + 8;

pub const STACKBOT_MAGIC: &[u8; 8] = b"STACKBOT";

/// Aurora Stage 1 in-image config block (`src/stage1_config.c`, 260 bytes).
/// Layout: `magic[16] | version: u32 LE (=1) | window_ms: u32 LE | esp_uuid[40] | stage2_path[192] | crc32: u32 LE`.
pub const AURORA_S1_CFG_MAGIC: &[u8; 16] = b"AURORA-S1-CFG01\0";
pub const AURORA_S1_CFG_SIZE: usize = 260;
pub const AURORA_S1_CFG_VERSION: u32 = 1;
pub const DEFAULT_STAGE2_PATH: &str = "m1n1/boot.bin";

pub const FDT_MAGIC: [u8; 4] = [0xd0, 0x0d, 0xfe, 0xed];
pub const GZIP_MAGIC: [u8; 3] = [0x1f, 0x8b, 0x08];

/// Legacy marker proving Stage 2 `aura` was compiled with `ESP_STAGE2=1` (hurdle #10).
pub const REQUIRED_GPU_MARKER: &[u8] = b"FDT: GPU: T6041";

/// Modern `nixos-aurora` Stage 2 markers (`aurora,aura-stage2-version` + `FDT: GPU` + `T6041`).
pub const AURA_STAGE2_VERSION_MARKER: &[u8] = b"aurora,aura-stage2-version";
pub const FDT_GPU_PREFIX_MARKER: &[u8] = b"FDT: GPU";
pub const T6041_MARKER: &[u8] = b"T6041";

/// Marker proving Stage 2 `aura` includes macOS 27.2.1 (`26B131`) DCP UUID (hurdle #11).
pub const REQUIRED_DCP_27_2_1_UUID: &[u8] = b"71F140DC-F18D-31B3-9772-537A5CC8400D";

/// Validates a standard hyphenated UUID (`8-4-4-4-12` hex digits) and returns lowercase.
pub fn normalize_uuid(input: &str) -> Result<String> {
    let trimmed = input.trim();
    let parts: Vec<&str> = trimmed.split('-').collect();
    let expected_lens = [8, 4, 4, 4, 12];
    if parts.len() != 5
        || parts
            .iter()
            .zip(expected_lens.iter())
            .any(|(p, &len)| p.len() != len || !p.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err(CoreError::InvalidUuid(trimmed.to_string()));
    }
    Ok(trimmed.to_ascii_lowercase())
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}

fn rfind_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack.windows(needle.len()).rposition(|w| w == needle)
}

/// Standard IEEE 802.3 CRC-32 (matches `tinf_crc32` in `aura/src/stage1_config.c`).
pub fn ieee_crc32(bytes: &[u8]) -> u32 {
    let mut crc: u32 = 0xffff_ffff;
    for &b in bytes {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xedb8_8320 & mask);
        }
    }
    !crc
}

/// Locates the 260-byte `AURORA-S1-CFG01\0` config block in `aura-boot.macho`, if present.
pub fn locate_aurora_s1_config(data: &[u8]) -> Option<usize> {
    let off = find_subslice(data, AURORA_S1_CFG_MAGIC)?;
    if off + AURORA_S1_CFG_SIZE <= data.len() {
        Some(off)
    } else {
        None
    }
}

/// Locates `STACKBOT` in legacy Stage 1 `m1n1.macho`, preferring `0x17fff8`, otherwise
/// searching backwards (`rfind_subslice`) for an 8-byte aligned occurrence so unaligned
/// `.rodata` string literals cannot false-match.
pub fn locate_stackbot(data: &[u8]) -> Result<usize> {
    if data.len() >= STACKBOT_OFFSET + STACKBOT_MAGIC.len()
        && &data[STACKBOT_OFFSET..STACKBOT_OFFSET + STACKBOT_MAGIC.len()] == STACKBOT_MAGIC
    {
        return Ok(STACKBOT_OFFSET);
    }

    let mut end = data.len();
    while let Some(off) = rfind_subslice(&data[..end], STACKBOT_MAGIC) {
        if off % 8 == 0 {
            return Ok(off);
        }
        end = off;
    }

    Err(CoreError::PatchAssertion(
        "Stage 1 m1n1.macho missing 8-byte aligned `STACKBOT` marker".into(),
    ))
}

/// Formats the canonical legacy Stage 1 `m1n1.macho` config payload for `STACKBOT + 8`.
pub fn format_stage1_config(esp_partuuid: &str) -> Result<String> {
    let uuid = normalize_uuid(esp_partuuid)?;
    Ok(format!(
        "chosen.asahi,efi-system-partition={uuid}\nchainload={uuid};{DEFAULT_STAGE2_PATH}\n"
    ))
}

/// Stamps Stage 1 `m1n1.macho` (`aura-boot.macho`):
/// - When `AURORA-S1-CFG01\0` is present (`aura` `src/stage1_config.c`), stamps the 260-byte
///   config block in-place with lowercase `esp_uuid`, `stage2_path = "m1n1/boot.bin"`, and
///   IEEE CRC-32 (leaving `.rodata` and `__PRELINK_INFO` completely untouched for `kmutil`).
/// - Otherwise falls back to legacy `STACKBOT + 8` stamping (8-byte aligned `rfind_subslice`).
///
/// Hurdle #8 fix by construction.
pub fn stamp_stage1_m1n1(data: &[u8], esp_partuuid: &str) -> Result<Vec<u8>> {
    let uuid = normalize_uuid(esp_partuuid)?;

    if let Some(off) = locate_aurora_s1_config(data) {
        let mut out = data.to_vec();
        let blk = &mut out[off..off + AURORA_S1_CFG_SIZE];

        // Preserve existing window_ms if valid (<= 99999), else 0.
        let existing_window = u32::from_le_bytes([blk[20], blk[21], blk[22], blk[23]]);
        let window_ms = if existing_window <= 99_999 {
            existing_window
        } else {
            0
        };

        blk[16..20].copy_from_slice(&AURORA_S1_CFG_VERSION.to_le_bytes());
        blk[20..24].copy_from_slice(&window_ms.to_le_bytes());

        // esp_uuid[40]: 36-char lowercase UUID + NUL padding
        blk[24..64].fill(0);
        blk[24..24 + uuid.len()].copy_from_slice(uuid.as_bytes());

        // stage2_path[192]: "m1n1/boot.bin" + NUL padding
        blk[64..256].fill(0);
        let path_bytes = DEFAULT_STAGE2_PATH.as_bytes();
        blk[64..64 + path_bytes.len()].copy_from_slice(path_bytes);

        // IEEE CRC-32 over bytes [16..256] (version + window_ms + esp_uuid + stage2_path)
        let crc = ieee_crc32(&blk[16..256]);
        blk[256..260].copy_from_slice(&crc.to_le_bytes());

        verify_stage1_m1n1_stamped(&out, Some(&uuid))?;
        return Ok(out);
    }

    // Legacy m1n1 fallback (`STACKBOT + 8`)
    let stackbot_off = locate_stackbot(data)?;
    let config_off = stackbot_off + STACKBOT_MAGIC.len();
    let payload = format_stage1_config(&uuid)?;
    let payload_bytes = payload.as_bytes();

    let mut out = data.to_vec();
    if out.len() < config_off + payload_bytes.len() {
        out.resize(config_off + payload_bytes.len(), 0);
    }

    out[config_off..config_off + payload_bytes.len()].copy_from_slice(payload_bytes);

    // Zero out any stale trailing text from a previous stamp until the first NUL byte.
    let mut cursor = config_off + payload_bytes.len();
    while cursor < out.len() && out[cursor] != 0 {
        out[cursor] = 0;
        cursor += 1;
    }

    verify_stage1_m1n1_stamped(&out, Some(&uuid))?;
    Ok(out)
}

/// Verifies that Stage 1 `m1n1.macho` has a valid stamped config (either `AURORA-S1-CFG01\0`
/// with valid IEEE CRC-32, or legacy `STACKBOT + 8` payload).
pub fn verify_stage1_m1n1_stamped(data: &[u8], expected_esp_uuid: Option<&str>) -> Result<String> {
    if let Some(off) = locate_aurora_s1_config(data) {
        let blk = &data[off..off + AURORA_S1_CFG_SIZE];
        let version = u32::from_le_bytes([blk[16], blk[17], blk[18], blk[19]]);
        let window_ms = u32::from_le_bytes([blk[20], blk[21], blk[22], blk[23]]);
        let stored_crc = u32::from_le_bytes([blk[256], blk[257], blk[258], blk[259]]);

        let esp_field = &blk[24..64];
        let path_field = &blk[64..256];

        if esp_field[0] == 0 && path_field[0] == 0 && stored_crc == 0 {
            return Err(CoreError::PatchAssertion(
                "Stage 1 AURORA-S1-CFG01 block is unstamped (factory proxy-only image)".into(),
            ));
        }

        if version != AURORA_S1_CFG_VERSION {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 AURORA-S1-CFG01 invalid version {version} (expected {AURORA_S1_CFG_VERSION})"
            )));
        }
        if window_ms > 99_999 {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 AURORA-S1-CFG01 invalid window_ms {window_ms}"
            )));
        }

        let calc_crc = ieee_crc32(&blk[16..256]);
        if calc_crc != stored_crc {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 AURORA-S1-CFG01 CRC32 mismatch: stored 0x{stored_crc:08x}, computed 0x{calc_crc:08x}"
            )));
        }

        let uuid_end = esp_field.iter().position(|&b| b == 0).unwrap_or(esp_field.len());
        if uuid_end != 36 || !esp_field[uuid_end..].iter().all(|&b| b == 0) {
            return Err(CoreError::PatchAssertion(
                "Stage 1 AURORA-S1-CFG01 esp_uuid must be 36-char NUL-padded UUID".into(),
            ));
        }
        let esp_uuid = std::str::from_utf8(&esp_field[..36]).map_err(|_| {
            CoreError::PatchAssertion("Stage 1 AURORA-S1-CFG01 esp_uuid is not UTF-8".into())
        })?;
        let norm_uuid = normalize_uuid(esp_uuid)?;
        if esp_uuid != norm_uuid {
            return Err(CoreError::PatchAssertion(
                "Stage 1 AURORA-S1-CFG01 esp_uuid must be lowercase".into(),
            ));
        }

        let path_end = path_field.iter().position(|&b| b == 0).unwrap_or(path_field.len());
        if path_end == 0
            || path_end == path_field.len()
            || !path_field[path_end..].iter().all(|&b| b == 0)
        {
            return Err(CoreError::PatchAssertion(
                "Stage 1 AURORA-S1-CFG01 stage2_path must be non-empty NUL-padded string".into(),
            ));
        }
        let stage2_path = std::str::from_utf8(&path_field[..path_end]).map_err(|_| {
            CoreError::PatchAssertion("Stage 1 AURORA-S1-CFG01 stage2_path is not UTF-8".into())
        })?;

        if let Some(expected) = expected_esp_uuid {
            let exp_norm = normalize_uuid(expected)?;
            if esp_uuid != exp_norm {
                return Err(CoreError::PatchAssertion(format!(
                    "Stage 1 AURORA-S1-CFG01 esp_uuid mismatch: expected `{exp_norm}`, got `{esp_uuid}`"
                )));
            }
        }

        return Ok(format!("{esp_uuid};{stage2_path}"));
    }

    // Legacy STACKBOT + 8 verification
    let stackbot_off = locate_stackbot(data)?;
    let config_off = stackbot_off + STACKBOT_MAGIC.len();
    if config_off >= data.len() {
        return Err(CoreError::PatchAssertion(
            "Stage 1 m1n1.macho has no payload after STACKBOT".into(),
        ));
    }

    let tail = &data[config_off..];
    let end = tail.iter().position(|&b| b == 0).unwrap_or(tail.len());
    let text = std::str::from_utf8(&tail[..end]).map_err(|_| {
        CoreError::PatchAssertion("Stage 1 payload after STACKBOT is not valid UTF-8".into())
    })?;

    if !text.contains("chosen.asahi,efi-system-partition=") || !text.contains("chainload=") {
        return Err(CoreError::PatchAssertion(
            "Stage 1 payload after STACKBOT is missing `efi-system-partition=` or `chainload=`"
                .into(),
        ));
    }

    if let Some(expected) = expected_esp_uuid {
        let expected_payload = format_stage1_config(expected)?;
        if text != expected_payload {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 payload mismatch: expected `{expected_payload}`, got `{text}`"
            )));
        }
    }

    Ok(text.to_string())
}

/// Inspection summary of a verified Stage 2 `boot.bin`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Stage2Inspection {
    pub fdt_offset: usize,
    pub fdt_totalsize: usize,
    pub fdt_count: usize,
    pub dtbs_end_offset: usize,
    pub image_gz_offset: usize,
}

fn validate_fdt_at(data: &[u8], off: usize) -> Option<usize> {
    if off % 4 != 0 || off.checked_add(40)? > data.len() {
        return None;
    }
    if &data[off..off + 4] != &FDT_MAGIC {
        return None;
    }
    let totalsize =
        u32::from_be_bytes([data[off + 4], data[off + 5], data[off + 6], data[off + 7]]) as usize;
    let off_dt_struct =
        u32::from_be_bytes([data[off + 8], data[off + 9], data[off + 10], data[off + 11]])
            as usize;
    let version = u32::from_be_bytes([
        data[off + 20],
        data[off + 21],
        data[off + 22],
        data[off + 23],
    ]);
    if totalsize >= 40
        && off.checked_add(totalsize)? <= data.len()
        && off_dt_struct >= 40
        && off_dt_struct < totalsize
        && (16..=17).contains(&version)
    {
        Some(totalsize)
    } else {
        None
    }
}

/// Locates the first embedded FDT (`0xd00dfeed`) and returns `(fdt_offset, fdt_totalsize)`.
///
/// Validates 4-byte alignment, header size (`>= 40`), FDT version (`16..=17`), and
/// `off_dt_struct < totalsize` so a literal `0xd00dfeed` inside `aura.bin` cannot false-match.
pub fn locate_fdt(data: &[u8]) -> Result<(usize, usize)> {
    let mut search_from = 0;
    while let Some(rel) = find_subslice(&data[search_from..], &FDT_MAGIC) {
        let off = search_from + rel;
        if let Some(totalsize) = validate_fdt_at(data, off) {
            return Ok((off, totalsize));
        }
        search_from = off + 1;
    }

    Err(CoreError::PatchAssertion(
        "Stage 2 boot.bin missing valid FDT magic (`0xd00dfeed`)".into(),
    ))
}

/// Verifies all Stage 2 `boot.bin` invariants across single-DTB and multi-DTB OEM images:
/// 1. `aurora,aura-stage2-version` or `FDT: GPU` marker exists before the first FDT (`ESP_STAGE2=1`).
/// 2. `1..N` contiguous valid FDTs starting at `first_fdt_off` (each `off % 4 == 0`, valid FDT
///    `totalsize`, **0 padding bytes** between consecutive FDTs).
/// 3. **0 padding bytes** after the last FDT before `Image.gz` (`0x1f 0x8b 0x08`).
/// 4. When `expected_board` is `Some(board)`, verifies `apple,<board>` is present among the FDTs.
pub fn verify_stage2_boot_bin_for_board(
    data: &[u8],
    expected_board: Option<&str>,
) -> Result<Stage2Inspection> {
    let (first_fdt_off, first_fdt_totalsize) = locate_fdt(data)?;

    if first_fdt_off % 4 != 0 {
        return Err(CoreError::PatchAssertion(format!(
            "FDT offset 0x{first_fdt_off:x} is not 4-byte aligned"
        )));
    }

    let pre_fdt = &data[..first_fdt_off];
    let has_stage2_marker = find_subslice(pre_fdt, AURA_STAGE2_VERSION_MARKER).is_some()
        || find_subslice(pre_fdt, FDT_GPU_PREFIX_MARKER).is_some();
    if !has_stage2_marker {
        return Err(CoreError::PatchAssertion(
            "Stage 2 boot.bin missing `aurora,aura-stage2-version` or `FDT: GPU` before first FDT (aura built without ESP_STAGE2=1!)"
                .into(),
        ));
    }

    // Walk 1..N contiguous FDTs with zero inter-DTB padding.
    let mut cursor = first_fdt_off;
    let mut fdt_count = 0usize;
    let mut fdt_slices: Vec<&[u8]> = Vec::new();

    loop {
        if cursor % 4 != 0 {
            return Err(CoreError::PatchAssertion(format!(
                "FDT #{fdt_count} at 0x{cursor:x} is not 4-byte aligned"
            )));
        }
        let totalsize = validate_fdt_at(data, cursor).ok_or_else(|| {
            CoreError::PatchAssertion(format!(
                "Invalid FDT #{fdt_count} header at 0x{cursor:x}"
            ))
        })?;
        fdt_slices.push(&data[cursor..cursor + totalsize]);
        fdt_count += 1;
        cursor += totalsize;

        if cursor + 4 <= data.len() && &data[cursor..cursor + 4] == &FDT_MAGIC {
            continue;
        }
        break;
    }

    if let Some(board) = expected_board {
        let compat_needle = format!("apple,{}\0", board.trim().to_ascii_lowercase());
        let found = fdt_slices
            .iter()
            .any(|fdt| find_subslice(fdt, compat_needle.as_bytes()).is_some());
        if !found {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 2 boot.bin does not contain an embedded DTB matching `apple,{}`",
                board.trim().to_ascii_lowercase()
            )));
        }
    }

    let dtbs_end_offset = cursor;
    let image_gz_offset = dtbs_end_offset;
    if image_gz_offset + GZIP_MAGIC.len() > data.len() {
        return Err(CoreError::PatchAssertion(format!(
            "Stage 2 boot.bin truncated after FDTs (first_fdt_off=0x{first_fdt_off:x}, dtbs_end=0x{dtbs_end_offset:x}, len=0x{:x})",
            data.len()
        )));
    }

    let next_bytes = &data[image_gz_offset..image_gz_offset + GZIP_MAGIC.len()];
    if next_bytes != &GZIP_MAGIC {
        return Err(CoreError::PatchAssertion(format!(
            "Padding or invalid payload after FDT at 0x{image_gz_offset:x}: expected gzip magic `1f 8b 08`, got `{:02x} {:02x} {:02x}`",
            next_bytes[0], next_bytes[1], next_bytes[2]
        )));
    }

    Ok(Stage2Inspection {
        fdt_offset: first_fdt_off,
        fdt_totalsize: first_fdt_totalsize,
        fdt_count,
        dtbs_end_offset,
        image_gz_offset,
    })
}

/// Verifies all Stage 2 `boot.bin` invariants (single or multi-DTB).
pub fn verify_stage2_boot_bin(data: &[u8]) -> Result<Stage2Inspection> {
    verify_stage2_boot_bin_for_board(data, None)
}

/// Patches Stage 2 `boot.bin` to set `root=PARTUUID=<linux_partuuid>` in `chosen.bootargs`,
/// space-padded before `\n` so the FDT remains 4-byte aligned with **0 padding bytes**
/// between FDT and `Image.gz`.
///
/// Hurdles #3, #9, #10, #11 fixed by construction.
pub fn patch_stage2_boot_bin(data: &[u8], linux_partuuid: &str) -> Result<Vec<u8>> {
    let uuid = normalize_uuid(linux_partuuid)?;
    let inspection = verify_stage2_boot_bin(data)?;
    let fdt_off = inspection.fdt_offset;

    let pre_fdt = &data[..fdt_off];
    if !pre_fdt.ends_with(b"\n") {
        return Err(CoreError::PatchAssertion(
            "Stage 2 bootargs block immediately before FDT must end with `\\n`".into(),
        ));
    }

    let line_start = rfind_subslice(pre_fdt, b"chosen.bootargs=").ok_or_else(|| {
        CoreError::PatchAssertion(
            "Stage 2 boot.bin missing `chosen.bootargs=` before FDT".into(),
        )
    })?;

    let bootargs_slice = &pre_fdt[line_start..fdt_off];
    let bootargs_str = std::str::from_utf8(bootargs_slice).map_err(|_| {
        CoreError::PatchAssertion("Stage 2 chosen.bootargs block is not valid UTF-8".into())
    })?;

    // Separate the chosen.bootargs line from any subsequent lines before FDT (if any).
    let (first_line, trailing_lines) = match bootargs_str.find('\n') {
        Some(nl) => (&bootargs_str[..nl], &bootargs_str[nl + 1..]),
        None => (bootargs_str, ""),
    };

    let updated_first_line = replace_root_bootarg(first_line, &uuid);

    let mut rebuilt_block = String::with_capacity(bootargs_slice.len() + 64);
    rebuilt_block.push_str(updated_first_line.trim_end_matches(' '));

    if trailing_lines.is_empty() {
        // Pad the single bootargs line with trailing spaces before `\n` so `fdt_off % 8 == 0`
        // (matching `build-boot-bin.py` and the FDT 8-byte alignment specification).
        let unpadded_end = line_start + rebuilt_block.len() + 1; // +1 for `\n`
        let pad = (8 - (unpadded_end % 8)) % 8;
        for _ in 0..pad {
            rebuilt_block.push(' ');
        }
        rebuilt_block.push('\n');
    } else {
        // Multi-line config before FDT: preserve subsequent lines, pad the last line before `\n`.
        rebuilt_block.push('\n');
        let trimmed_trailing = trailing_lines.trim_end_matches('\n').trim_end_matches(' ');
        rebuilt_block.push_str(trimmed_trailing);
        let unpadded_end = line_start + rebuilt_block.len() + 1;
        let pad = (8 - (unpadded_end % 8)) % 8;
        for _ in 0..pad {
            rebuilt_block.push(' ');
        }
        rebuilt_block.push('\n');
    }

    let mut out = Vec::with_capacity(line_start + rebuilt_block.len() + (data.len() - fdt_off));
    out.extend_from_slice(&data[..line_start]);
    out.extend_from_slice(rebuilt_block.as_bytes());
    out.extend_from_slice(&data[fdt_off..]);

    // Re-verify all invariants on the patched image!
    let new_insp = verify_stage2_boot_bin(&out)?;
    if new_insp.fdt_offset % 8 != 0 {
        return Err(CoreError::PatchAssertion(format!(
            "Patched Stage 2 FDT offset 0x{:x} is not 8-byte aligned",
            new_insp.fdt_offset
        )));
    }
    let expected_root = format!("root=PARTUUID={uuid}");
    if find_subslice(&out[line_start..new_insp.fdt_offset], expected_root.as_bytes()).is_none() {
        return Err(CoreError::PatchAssertion(
            "Patched Stage 2 boot.bin failed post-check for `root=PARTUUID=...`".into(),
        ));
    }

    Ok(out)
}

fn replace_root_bootarg(line: &str, linux_partuuid_lower: &str) -> String {
    let prefix = "chosen.bootargs=";
    let (head, args_str) = match line.strip_prefix(prefix) {
        Some(rest) => (prefix, rest),
        None => ("", line),
    };

    let replacement = format!("root=PARTUUID={linux_partuuid_lower}");
    let mut found_root = false;
    let mut tokens: Vec<String> = Vec::new();

    for tok in args_str.split_whitespace() {
        if tok.starts_with("root=") {
            tokens.push(replacement.clone());
            found_root = true;
        } else {
            tokens.push(tok.to_string());
        }
    }

    if !found_root {
        tokens.push(replacement);
    }

    format!("{head}{}", tokens.join(" "))
}

// --- Stage 1 CTXR Execute Window Padding (mirrors src/aura/tools/macho_boot_object.py) ---

pub const MACHO_PAGE: u64 = 0x4000;
pub const EXECUTE_WINDOW_SIZE: u64 = 128 << 20;
pub const EXECUTE_WINDOW_ALIGNMENT: u64 = 2 << 20;
pub const EXECUTE_WINDOW_AURA_SLOT: u64 = 16 << 20;

const MH_MAGIC_64: u32 = 0xFEED_FACF;
const CPU_TYPE_ARM64: u32 = 0x0100_000C;
const MH_FILESET: u32 = 12;

const LC_SYMTAB: u32 = 0x2;
const LC_UNIXTHREAD: u32 = 0x5;
const LC_DYSYMTAB: u32 = 0xB;
const LC_SEGMENT_64: u32 = 0x19;
const LC_UUID: u32 = 0x1B;
const LC_BUILD_VERSION: u32 = 0x32;
const LC_DYLD_CHAINED_FIXUPS: u32 = 0x8000_0034;
const LC_FILESET_ENTRY: u32 = 0x8000_0035;

const ARM_THREAD_STATE64: u32 = 6;
const MACHO_ENTRY_OFFSET: u64 = 0x800;
const LOAD_HEADER_OFFSET: usize = 0x808;
const LOAD_HEADER_MAGIC: &[u8; 8] = b"AURALOAD";
const REQUIRED_MACHO_SEGMENTS: &[&str] =
    &["__TEXT", "__TEXT_EXEC", "__PRELINK_INFO", "__LINKEDIT"];

pub const fn execute_window_code_size(window: u64, slot: u64) -> u64 {
    slot + (EXECUTE_WINDOW_ALIGNMENT - MACHO_PAGE) + window
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MachoSegment {
    pub vmaddr: u64,
    pub vmsize: u64,
    pub fileoff: u64,
    pub filesize: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MachoBootLayout {
    pub segments: BTreeMap<String, MachoSegment>,
    pub entry: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PaddedMachoParts {
    pub head: Vec<u8>,
    pub padding: usize,
    pub tail: Vec<u8>,
    pub read_only_size: u64,
}

impl PaddedMachoParts {
    pub fn total_len(&self) -> u64 {
        self.head.len() as u64 + self.padding as u64 + self.tail.len() as u64
    }

    pub fn to_vec(&self) -> Vec<u8> {
        let mut out = vec![0u8; self.head.len() + self.padding + self.tail.len()];
        out[..self.head.len()].copy_from_slice(&self.head);
        let tail_start = self.head.len() + self.padding;
        out[tail_start..].copy_from_slice(&self.tail);
        out
    }

    /// Writes `head`, a sparse zero hole of `padding` bytes, and `tail` atomically to `dest`.
    pub fn write_sparse(&self, dest: &Path) -> Result<()> {
        let parent = dest.parent().unwrap_or_else(|| Path::new("."));
        std::fs::create_dir_all(parent)?;
        let fname = dest
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("m1n1.macho");
        let tmp_path = parent.join(format!(".{fname}.{}.tmp", std::process::id()));
        let write_res = (|| -> Result<()> {
            let file = std::fs::OpenOptions::new()
                .create(true)
                .truncate(true)
                .read(true)
                .write(true)
                .open(&tmp_path)?;
            let total = self.total_len();
            file.set_len(total)?;
            file.write_all_at(&self.head, 0)?;
            let tail_off = self.head.len() as u64 + self.padding as u64;
            file.write_all_at(&self.tail, tail_off)?;
            file.sync_all()?;

            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                file.set_permissions(std::fs::Permissions::from_mode(0o644))?;
            }
            drop(file);
            std::fs::rename(&tmp_path, dest)?;
            Ok(())
        })();
        if write_res.is_err() {
            let _ = std::fs::remove_file(&tmp_path);
        }
        write_res
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Stage1Prepared {
    Unchanged(Vec<u8>),
    Sparse(PaddedMachoParts),
}

impl Stage1Prepared {
    pub fn write_to(&self, dest: &Path) -> Result<()> {
        match self {
            Self::Unchanged(bytes) => {
                if let Some(parent) = dest.parent() {
                    std::fs::create_dir_all(parent)?;
                }
                let mut f = std::fs::File::create(dest)?;
                f.write_all(bytes)?;
                f.sync_all()?;
                Ok(())
            }
            Self::Sparse(parts) => parts.write_sparse(dest),
        }
    }

    pub fn is_padded(&self) -> bool {
        matches!(self, Self::Sparse(_))
    }
}

fn macho_u32(blob: &[u8], off: usize) -> Result<u32> {
    let end = off
        .checked_add(4)
        .filter(|&e| e <= blob.len())
        .ok_or_else(|| CoreError::PatchAssertion("Mach-O header truncated (u32)".into()))?;
    Ok(u32::from_le_bytes(blob[off..end].try_into().unwrap()))
}

fn macho_u64(blob: &[u8], off: usize) -> Result<u64> {
    let end = off
        .checked_add(8)
        .filter(|&e| e <= blob.len())
        .ok_or_else(|| CoreError::PatchAssertion("Mach-O header truncated (u64)".into()))?;
    Ok(u64::from_le_bytes(blob[off..end].try_into().unwrap()))
}

fn put_u32_le(blob: &mut [u8], off: usize, val: u32) {
    blob[off..off + 4].copy_from_slice(&val.to_le_bytes());
}

fn put_u64_le(blob: &mut [u8], off: usize, val: u64) {
    blob[off..off + 8].copy_from_slice(&val.to_le_bytes());
}

fn seg_name_str(raw: &[u8]) -> String {
    let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
    String::from_utf8_lossy(&raw[..end]).into_owned()
}

/// Validates and parses an `MH_FILESET` Mach-O boot object layout (mirroring `macho_boot_object.layout`).
pub fn parse_macho_boot_layout(
    blob: &[u8],
    file_size_override: Option<u64>,
) -> Result<MachoBootLayout> {
    let total = file_size_override.unwrap_or(blob.len() as u64);
    if macho_u32(blob, 0)? != MH_MAGIC_64 || macho_u32(blob, 4)? != CPU_TYPE_ARM64 {
        return Err(CoreError::PatchAssertion(
            "Stage 1 m1n1.macho is not a 64-bit Arm Mach-O image".into(),
        ));
    }
    if macho_u32(blob, 12)? != MH_FILESET {
        return Err(CoreError::PatchAssertion(
            "Stage 1 m1n1.macho is not an MH_FILESET boot object".into(),
        ));
    }
    let count = macho_u32(blob, 16)? as usize;
    let size = macho_u32(blob, 20)? as usize;
    if 32usize.saturating_add(size) > blob.len() {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O load commands are truncated".into(),
        ));
    }

    let mut segments = BTreeMap::new();
    let mut entry: Option<u64> = None;
    let mut offset = 32usize;

    for _ in 0..count {
        let cmd = macho_u32(blob, offset)?;
        let len = macho_u32(blob, offset + 4)? as usize;
        if len < 8 || len % 8 != 0 || offset + len > 32 + size {
            return Err(CoreError::PatchAssertion(
                "Stage 1 Mach-O has malformed load command".into(),
            ));
        }
        if cmd == LC_SEGMENT_64 {
            if len < 72 {
                return Err(CoreError::PatchAssertion(
                    "Stage 1 Mach-O has malformed LC_SEGMENT_64".into(),
                ));
            }
            let name = seg_name_str(&blob[offset + 8..offset + 24]);
            if segments.contains_key(&name) {
                return Err(CoreError::PatchAssertion(format!(
                    "Stage 1 Mach-O has duplicate segment {name}"
                )));
            }
            segments.insert(
                name,
                MachoSegment {
                    vmaddr: macho_u64(blob, offset + 24)?,
                    vmsize: macho_u64(blob, offset + 32)?,
                    fileoff: macho_u64(blob, offset + 40)?,
                    filesize: macho_u64(blob, offset + 48)?,
                },
            );
        } else if cmd == LC_UNIXTHREAD {
            if len < 16 + 34 * 8 || macho_u32(blob, offset + 8)? != ARM_THREAD_STATE64 {
                return Err(CoreError::PatchAssertion(
                    "Stage 1 Mach-O has malformed LC_UNIXTHREAD".into(),
                ));
            }
            entry = Some(macho_u64(blob, offset + 16 + 32 * 8)?);
        }
        offset += len;
    }

    if offset != 32 + size {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O load command sizes disagree".into(),
        ));
    }

    if let Some(boot) = segments.get("__TEXT_BOOT_EXEC") {
        if boot.vmsize != 0 || boot.filesize != 0 {
            return Err(CoreError::PatchAssertion(
                "Stage 1 Mach-O contains nonzero __TEXT_BOOT_EXEC (iBoot would enter SPTM)".into(),
            ));
        }
    }

    for &req in REQUIRED_MACHO_SEGMENTS {
        if !segments.contains_key(req) {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 Mach-O missing required segment {req}"
            )));
        }
    }

    let text = &segments["__TEXT"];
    if text.fileoff != 0 {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O __TEXT segment is not at offset 0".into(),
        ));
    }
    let base = text.vmaddr;

    for (name, seg) in &segments {
        if seg.vmsize != 0
            && !(seg.vmaddr >= base
                && seg.fileoff == seg.vmaddr - base
                && seg.filesize == seg.vmsize
                && seg.fileoff <= total
                && seg.filesize <= total - seg.fileoff)
        {
            return Err(CoreError::PatchAssertion(format!(
                "Stage 1 Mach-O segment {name} is not file-backed at its virtual offset"
            )));
        }
    }

    let code = &segments["__TEXT_EXEC"];
    let Some(entry_pc) = entry else {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O missing LC_UNIXTHREAD entry point".into(),
        ));
    };
    if entry_pc < code.vmaddr || entry_pc >= code.vmaddr + code.vmsize {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O entry point is outside __TEXT_EXEC".into(),
        ));
    }

    Ok(MachoBootLayout {
        segments,
        entry: entry_pc,
    })
}

/// Returns `true` if `data` is an execute-window-padded Stage 1 Mach-O (`__TEXT_EXEC.vmsize > 16 MiB`).
pub fn is_stage1_execute_window_padded(data: &[u8]) -> Result<bool> {
    if data.len() < 32 {
        return Ok(false);
    }
    let magic = macho_u32(data, 0)?;
    let filetype = macho_u32(data, 12)?;
    if magic != MH_MAGIC_64 || filetype != MH_FILESET {
        return Ok(false);
    }
    let layout = parse_macho_boot_layout(data, None)?;
    Ok(layout.segments["__TEXT_EXEC"].vmsize > EXECUTE_WINDOW_AURA_SLOT)
}

/// Pads an unpadded `MH_FILESET` Stage 1 boot object's `__TEXT_EXEC` for M4's 128 MiB CTXR
/// execute window (mirroring `src/aura/tools/macho_boot_object.py:251-346`).
pub fn expand_execute_window(blob: &[u8]) -> Result<PaddedMachoParts> {
    expand_execute_window_with(blob, EXECUTE_WINDOW_SIZE, EXECUTE_WINDOW_AURA_SLOT)
}

pub fn expand_execute_window_with(blob: &[u8], window: u64, slot: u64) -> Result<PaddedMachoParts> {
    if window == 0 || window % MACHO_PAGE != 0 || slot % MACHO_PAGE != 0 {
        return Err(CoreError::PatchAssertion(
            "Execute window or slot size is not page-aligned".into(),
        ));
    }
    if window > (1 << 40) || slot > (1 << 40) {
        return Err(CoreError::PatchAssertion(
            "Execute window or slot size is too large".into(),
        ));
    }

    let layout = parse_macho_boot_layout(blob, None)?;
    let code = &layout.segments["__TEXT_EXEC"];
    if layout.entry != code.vmaddr + MACHO_ENTRY_OFFSET {
        return Err(CoreError::PatchAssertion(
            "Stage 1 Mach-O does not enter aura at its 0x800 entry point".into(),
        ));
    }

    let mut b = blob.to_vec();
    let start = code.fileoff as usize;
    if start + 0x820 > b.len()
        || &b[start + LOAD_HEADER_OFFSET..start + LOAD_HEADER_OFFSET + 8] != LOAD_HEADER_MAGIC
    {
        return Err(CoreError::PatchAssertion(
            "Stage 1 __TEXT_EXEC does not start with AURALOAD header".into(),
        ));
    }
    let image_size = macho_u64(&b, start + LOAD_HEADER_OFFSET + 16)?;
    if image_size > slot || code.vmsize > slot {
        return Err(CoreError::PatchAssertion(
            "Stage 1 aura image does not fit the 16 MiB execute-window slot".into(),
        ));
    }

    let code_size = execute_window_code_size(window, slot);
    let growth = code_size - code.vmsize;
    let code_end = code.vmaddr + code.vmsize;
    let file_end = code.fileoff + code.filesize;
    if file_end % MACHO_PAGE != 0 || code.vmaddr % MACHO_PAGE != 0 {
        return Err(CoreError::PatchAssertion(
            "Stage 1 __TEXT_EXEC is not page-aligned".into(),
        ));
    }

    let moved32 = |val: u64| -> Result<u32> {
        let moved = val
            .checked_add(growth)
            .ok_or_else(|| CoreError::PatchAssertion("execute window overflow".into()))?;
        if moved >= (1u64 << 32) {
            return Err(CoreError::PatchAssertion(
                "Stage 1 execute window offset exceeds 32 bits".into(),
            ));
        }
        Ok(moved as u32)
    };

    let mut headers: Vec<usize> = vec![0];
    let mut seen_headers: HashSet<usize> = HashSet::new();
    let mut index = 0usize;

    while index < headers.len() {
        let header_at = headers[index];
        index += 1;
        if !seen_headers.insert(header_at) {
            return Err(CoreError::PatchAssertion(
                "Stage 1 Mach-O fileset member repeats".into(),
            ));
        }
        if macho_u32(&b, header_at)? != MH_MAGIC_64 {
            return Err(CoreError::PatchAssertion(
                "Stage 1 fileset member missing Mach-O header".into(),
            ));
        }
        let ncmds = macho_u32(&b, header_at + 16)? as usize;
        let mut offset = header_at + 32;

        for _ in 0..ncmds {
            let cmd = macho_u32(&b, offset)?;
            let len = macho_u32(&b, offset + 4)? as usize;
            if len < 8 || offset + len > b.len() {
                return Err(CoreError::PatchAssertion(
                    "Stage 1 Mach-O malformed load command".into(),
                ));
            }
            match cmd {
                LC_SEGMENT_64 => {
                    if len < 72 {
                        return Err(CoreError::PatchAssertion(
                            "Stage 1 Mach-O malformed LC_SEGMENT_64".into(),
                        ));
                    }
                    let vmaddr = macho_u64(&b, offset + 24)?;
                    let vmsize = macho_u64(&b, offset + 32)?;
                    let name = seg_name_str(&b[offset + 8..offset + 24]);
                    if name == "__TEXT_EXEC" {
                        if vmaddr != code.vmaddr || vmsize != code.vmsize {
                            return Err(CoreError::PatchAssertion(
                                "Stage 1 Mach-O headers disagree about __TEXT_EXEC".into(),
                            ));
                        }
                        put_u64_le(&mut b, offset + 32, code_size);
                        put_u64_le(&mut b, offset + 48, code_size);
                    } else if vmaddr >= code_end {
                        put_u64_le(&mut b, offset + 24, vmaddr + growth);
                        let old_fileoff = macho_u64(&b, offset + 40)?;
                        put_u64_le(&mut b, offset + 40, old_fileoff + growth);
                        let sections = macho_u32(&b, offset + 64)? as usize;
                        if len != 72 + 80 * sections {
                            return Err(CoreError::PatchAssertion(
                                "Stage 1 Mach-O malformed segment sections".into(),
                            ));
                        }
                        for section in 0..sections {
                            let at = offset + 72 + 80 * section;
                            let s_addr = macho_u64(&b, at + 32)?;
                            put_u64_le(&mut b, at + 32, s_addr + growth);
                            let s_off = macho_u32(&b, at + 48)? as u64;
                            if s_off != 0 {
                                let new_off = moved32(s_off)?;
                                put_u32_le(&mut b, at + 48, new_off);
                            }
                        }
                    } else if vmaddr + vmsize > code.vmaddr {
                        return Err(CoreError::PatchAssertion(format!(
                            "Stage 1 Mach-O segment {name} overlaps __TEXT_EXEC"
                        )));
                    }
                }
                LC_DYLD_CHAINED_FIXUPS => {
                    let data = macho_u32(&b, offset + 8)? as usize;
                    let starts_rel = macho_u32(&b, data + 4)? as usize;
                    let starts = data + starts_rel;
                    let seg_count = macho_u32(&b, starts)? as usize;
                    for seg in 0..seg_count {
                        if macho_u32(&b, starts + 4 + 4 * seg)? != 0 {
                            return Err(CoreError::PatchAssertion(
                                "Stage 1 Mach-O has non-empty chained fixups".into(),
                            ));
                        }
                    }
                    if (data as u64) >= file_end {
                        let new_data = moved32(data as u64)?;
                        put_u32_le(&mut b, offset + 8, new_data);
                    }
                }
                LC_FILESET_ENTRY => {
                    let entry_vm = macho_u64(&b, offset + 8)?;
                    let entry_off = macho_u64(&b, offset + 16)?;
                    if entry_vm >= code.vmaddr || entry_off >= code.fileoff {
                        return Err(CoreError::PatchAssertion(
                            "Stage 1 fileset member is not before __TEXT_EXEC".into(),
                        ));
                    }
                    headers.push(entry_off as usize);
                }
                LC_SYMTAB | LC_DYSYMTAB => {
                    if b[offset + 8..offset + len].iter().any(|&byte| byte != 0) {
                        return Err(CoreError::PatchAssertion(
                            "Stage 1 Mach-O has non-empty symbol table".into(),
                        ));
                    }
                }
                LC_UNIXTHREAD | LC_UUID | LC_BUILD_VERSION => {}
                other => {
                    return Err(CoreError::PatchAssertion(format!(
                        "Stage 1 Mach-O has unmovable load command 0x{other:x}"
                    )));
                }
            }
            offset += len;
        }
    }

    let split_at = file_end as usize;
    let head = b[..split_at].to_vec();
    let tail = b[split_at..].to_vec();
    let total_size = head.len() as u64 + growth + tail.len() as u64;
    parse_macho_boot_layout(&head, Some(total_size))?;

    Ok(PaddedMachoParts {
        head,
        padding: growth as usize,
        tail,
        read_only_size: code.fileoff + code_size,
    })
}

/// Prepares a stamped Stage 1 `m1n1.macho` for the target Mac's `chip_id`:
/// - For M4 (`uses_execute_window(chip_id) == true`): pads `__TEXT_EXEC` if unpadded, or keeps as-is if already padded.
/// - For M1–M3 (`uses_execute_window(chip_id) == false`): **fails closed** (`CoreError::PatchAssertion`)
///   if given an execute-window-padded `m1n1.macho`, or keeps unpadded as-is.
pub fn prepare_stage1_for_chip(stamped_stage1: &[u8], chip_id: u32) -> Result<Stage1Prepared> {
    let is_padded = is_stage1_execute_window_padded(stamped_stage1)?;
    if uses_execute_window(chip_id) {
        if is_padded {
            Ok(Stage1Prepared::Unchanged(stamped_stage1.to_vec()))
        } else {
            Ok(Stage1Prepared::Sparse(expand_execute_window(stamped_stage1)?))
        }
    } else if is_padded {
        Err(CoreError::PatchAssertion(format!(
            "Refusing execute-window-padded Stage 1 m1n1.macho on chip 0x{chip_id:04x} (M1–M3 require unpadded aura-boot.macho)"
        )))
    } else {
        Ok(Stage1Prepared::Unchanged(stamped_stage1.to_vec()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ESP_UUID: &str = "242BF68C-2234-42C2-ADE7-DE09B91B35AD";
    const LINUX_UUID: &str = "46CEBFFE-ED10-4B7E-A15F-DB8E14FCBA14";

    fn make_synthetic_stage1(total_size: usize) -> Vec<u8> {
        let mut buf = vec![0u8; total_size];
        buf[STACKBOT_OFFSET..STACKBOT_OFFSET + 8].copy_from_slice(STACKBOT_MAGIC);
        buf
    }

    fn make_synthetic_stage2(bootargs: &str, fdt_pad_bytes: &[u8]) -> Vec<u8> {
        make_synthetic_stage2_multi(bootargs, &[b"apple,j616c\0apple,t6041\0"], fdt_pad_bytes)
    }

    fn make_synthetic_stage2_multi(
        bootargs: &str,
        compat_blobs: &[&[u8]],
        fdt_pad_bytes: &[u8],
    ) -> Vec<u8> {
        let mut buf = Vec::new();
        // Simulated Stage 2 aura binary containing generic Stage 2 markers
        buf.extend_from_slice(b"AURA_STAGE2_HEADER__");
        buf.extend_from_slice(AURA_STAGE2_VERSION_MARKER);
        buf.extend_from_slice(b"__");
        buf.extend_from_slice(FDT_GPU_PREFIX_MARKER);
        buf.extend_from_slice(b"\0\0\0\0");

        // Pad up to 4-byte boundary before bootargs
        while buf.len() % 4 != 0 {
            buf.push(0);
        }

        buf.extend_from_slice(bootargs.as_bytes());
        let unpadded = buf.len() + 1;
        let pad = (4 - (unpadded % 4)) % 4;
        for _ in 0..pad {
            buf.push(b' ');
        }
        buf.push(b'\n');
        assert_eq!(buf.len() % 4, 0);

        for compat in compat_blobs {
            let mut fdt = vec![0u8; 40];
            fdt.extend_from_slice(compat);
            while fdt.len() % 4 != 0 {
                fdt.push(0);
            }
            let fdt_size = fdt.len() as u32;
            fdt[0..4].copy_from_slice(&FDT_MAGIC);
            fdt[4..8].copy_from_slice(&fdt_size.to_be_bytes());
            fdt[8..12].copy_from_slice(&40u32.to_be_bytes()); // off_dt_struct
            fdt[20..24].copy_from_slice(&17u32.to_be_bytes()); // version
            fdt[24..28].copy_from_slice(&16u32.to_be_bytes()); // last_comp_version
            buf.extend_from_slice(&fdt);
        }

        // Optional buggy padding (should be empty for valid boot.bin)
        buf.extend_from_slice(fdt_pad_bytes);

        // Gzip Image.gz payload
        buf.extend_from_slice(&GZIP_MAGIC);
        buf.extend_from_slice(b"\x00\x00\x00\x00FAKE_KERNEL_PAYLOAD");
        buf
    }

    #[test]
    fn stamps_stage1_m1n1_at_stackbot_plus_8() {
        let raw = make_synthetic_stage1(STACKBOT_OFFSET + 0x1000);
        // Unstamped should fail verification
        assert!(verify_stage1_m1n1_stamped(&raw, None).is_err());

        let stamped = stamp_stage1_m1n1(&raw, ESP_UUID).unwrap();
        assert_eq!(stamped.len(), raw.len());

        let expected = format!(
            "chosen.asahi,efi-system-partition={}\nchainload={};m1n1/boot.bin\n",
            ESP_UUID.to_ascii_lowercase(),
            ESP_UUID.to_ascii_lowercase()
        );
        assert_eq!(
            &stamped[STAGE1_CONFIG_OFFSET..STAGE1_CONFIG_OFFSET + expected.len()],
            expected.as_bytes()
        );
        assert_eq!(stamped[STAGE1_CONFIG_OFFSET + expected.len()], 0);
        verify_stage1_m1n1_stamped(&stamped, Some(ESP_UUID)).unwrap();
    }

    #[test]
    fn patches_stage2_boot_bin_root_partuuid_and_preserves_zero_padding() {
        let raw = make_synthetic_stage2(
            "chosen.bootargs=console=tty0 root=PARTLABEL=os rootwait rw",
            &[],
        );
        let patched = patch_stage2_boot_bin(&raw, LINUX_UUID).unwrap();
        let insp = verify_stage2_boot_bin(&patched).unwrap();

        assert_eq!(insp.fdt_offset % 4, 0);
        assert_eq!(insp.image_gz_offset, insp.fdt_offset + insp.fdt_totalsize);
        assert_eq!(
            &patched[insp.image_gz_offset..insp.image_gz_offset + 3],
            &GZIP_MAGIC
        );

        let pre_fdt_str = String::from_utf8_lossy(&patched[..insp.fdt_offset]);
        assert!(pre_fdt_str.contains(&format!(
            "root=PARTUUID={}",
            LINUX_UUID.to_ascii_lowercase()
        )));
        assert!(!pre_fdt_str.contains("root=PARTLABEL=os"));
    }

    #[test]
    fn rejects_stage2_with_2_byte_zero_padding_between_fdt_and_image_gz() {
        // Hurdle #9 regression test
        let buggy = make_synthetic_stage2(
            "chosen.bootargs=root=PARTLABEL=os rootwait",
            &[0x00, 0x00],
        );
        let err = patch_stage2_boot_bin(&buggy, LINUX_UUID).unwrap_err();
        assert!(matches!(err, CoreError::PatchAssertion(msg) if msg.contains("Padding")));
    }

    #[test]
    fn rejects_stage2_missing_stage2_markers() {
        let mut no_marker = make_synthetic_stage2("chosen.bootargs=root=PARTLABEL=os", &[]);
        for needle in [AURA_STAGE2_VERSION_MARKER, FDT_GPU_PREFIX_MARKER] {
            if let Some(pos) = find_subslice(&no_marker, needle) {
                no_marker[pos..pos + needle.len()].fill(b'X');
            }
        }
        let err = verify_stage2_boot_bin(&no_marker).unwrap_err();
        assert!(matches!(err, CoreError::PatchAssertion(msg) if msg.contains("ESP_STAGE2=1")));
    }

    #[test]
    fn verifies_and_patches_multi_dtb_stage2_for_target_board() {
        let raw = make_synthetic_stage2_multi(
            "chosen.bootargs=console=tty0 root=LABEL=os rootwait rw",
            &[
                b"apple,j293\0apple,t8103\0",
                b"apple,j413\0apple,t8112\0",
                b"apple,j616c\0apple,t6041\0",
            ],
            &[],
        );
        let insp = verify_stage2_boot_bin_for_board(&raw, Some("j413")).unwrap();
        assert_eq!(insp.fdt_count, 3);
        assert!(insp.dtbs_end_offset > insp.fdt_offset + insp.fdt_totalsize);
        assert_eq!(insp.image_gz_offset, insp.dtbs_end_offset);

        // Missing board must fail
        assert!(verify_stage2_boot_bin_for_board(&raw, Some("j999")).is_err());

        let patched = patch_stage2_boot_bin(&raw, LINUX_UUID).unwrap();
        let post = verify_stage2_boot_bin_for_board(&patched, Some("j293")).unwrap();
        assert_eq!(post.fdt_count, 3);
        assert_eq!(&patched[post.image_gz_offset..post.image_gz_offset + 3], &GZIP_MAGIC);
    }

    fn make_synthetic_unpadded_macho(esp_uuid: Option<&str>) -> Vec<u8> {
        let page = MACHO_PAGE as usize;
        let va_base = 0xFFFF_FE00_0700_4000u64;
        let header_size = 0x8000u64;
        let kernel_header_size = 0x8000u64;
        let image_offset = header_size + kernel_header_size;
        let raw_size = page as u64 * 4; // 64 KiB
        let text = va_base;
        let kernel = va_base + header_size;
        let image = va_base + image_offset;
        let info = image + raw_size;
        let data = info + page as u64;
        let linkedit = data + page as u64;
        let end = linkedit + page as u64;
        let entry = image + MACHO_ENTRY_OFFSET;

        let seg_cmd = |name: &str, vmaddr: u64, size: u64, prot: u32, sections: &[(&str, u64, u64)]| -> Vec<u8> {
            let mut v = Vec::new();
            let cmdsize = 72 + 80 * sections.len() as u32;
            v.extend_from_slice(&LC_SEGMENT_64.to_le_bytes());
            v.extend_from_slice(&cmdsize.to_le_bytes());
            let mut sname = [0u8; 16];
            sname[..name.len()].copy_from_slice(name.as_bytes());
            v.extend_from_slice(&sname);
            v.extend_from_slice(&vmaddr.to_le_bytes());
            v.extend_from_slice(&size.to_le_bytes());
            v.extend_from_slice(&(vmaddr - va_base).to_le_bytes());
            v.extend_from_slice(&size.to_le_bytes());
            v.extend_from_slice(&prot.to_le_bytes());
            v.extend_from_slice(&prot.to_le_bytes());
            v.extend_from_slice(&(sections.len() as u32).to_le_bytes());
            v.extend_from_slice(&0u32.to_le_bytes());
            for &(sec, addr, len) in sections {
                let mut sec_name = [0u8; 16];
                sec_name[..sec.len()].copy_from_slice(sec.as_bytes());
                v.extend_from_slice(&sec_name);
                v.extend_from_slice(&sname);
                v.extend_from_slice(&addr.to_le_bytes());
                v.extend_from_slice(&len.to_le_bytes());
                v.extend_from_slice(&((addr - va_base) as u32).to_le_bytes());
                v.extend_from_slice(&[0u8; 28]);
            }
            v
        };

        let thread_cmd = |pc: u64| -> Vec<u8> {
            let mut v = Vec::new();
            v.extend_from_slice(&LC_UNIXTHREAD.to_le_bytes());
            v.extend_from_slice(&(16u32 + 34 * 8).to_le_bytes());
            v.extend_from_slice(&ARM_THREAD_STATE64.to_le_bytes());
            v.extend_from_slice(&0x44u32.to_le_bytes());
            for r in 0..34 {
                let val = if r == 32 { pc } else if r == 16 { image } else { 0 };
                v.extend_from_slice(&val.to_le_bytes());
            }
            v
        };

        let wrap_hdr = |filetype: u32, cmds: &[Vec<u8>]| -> Vec<u8> {
            let payload_len: usize = cmds.iter().map(|c| c.len()).sum();
            let mut h = Vec::new();
            h.extend_from_slice(&MH_MAGIC_64.to_le_bytes());
            h.extend_from_slice(&CPU_TYPE_ARM64.to_le_bytes());
            h.extend_from_slice(&0xC000_0002u32.to_le_bytes());
            h.extend_from_slice(&filetype.to_le_bytes());
            h.extend_from_slice(&(cmds.len() as u32).to_le_bytes());
            h.extend_from_slice(&(payload_len as u32).to_le_bytes());
            h.extend_from_slice(&0u32.to_le_bytes());
            h.extend_from_slice(&0u32.to_le_bytes());
            for c in cmds {
                h.extend_from_slice(c);
            }
            h
        };

        let mut fixups = Vec::new();
        // header: version=0, starts_offset=28, imports_offset=56, symbols_offset=56, ...
        fixups.extend_from_slice(&0u32.to_le_bytes());
        fixups.extend_from_slice(&28u32.to_le_bytes());
        fixups.extend_from_slice(&56u32.to_le_bytes());
        fixups.extend_from_slice(&56u32.to_le_bytes());
        fixups.extend_from_slice(&0u32.to_le_bytes());
        fixups.extend_from_slice(&1u32.to_le_bytes());
        fixups.extend_from_slice(&0u32.to_le_bytes());
        // starts: seg_count=6, all 0
        fixups.extend_from_slice(&6u32.to_le_bytes());
        for _ in 0..6 {
            fixups.extend_from_slice(&0u32.to_le_bytes());
        }

        let mut fileset_cmd = Vec::new();
        let member = b"com.apple.kernel\0";
        let member_len = (32 + member.len() + 7) & !7;
        fileset_cmd.extend_from_slice(&LC_FILESET_ENTRY.to_le_bytes());
        fileset_cmd.extend_from_slice(&(member_len as u32).to_le_bytes());
        fileset_cmd.extend_from_slice(&kernel.to_le_bytes());
        fileset_cmd.extend_from_slice(&(kernel - va_base).to_le_bytes());
        fileset_cmd.extend_from_slice(&32u32.to_le_bytes());
        fileset_cmd.extend_from_slice(&0u32.to_le_bytes());
        fileset_cmd.extend_from_slice(member);
        fileset_cmd.resize(member_len, 0);

        let mut fixup_cmd = Vec::new();
        fixup_cmd.extend_from_slice(&LC_DYLD_CHAINED_FIXUPS.to_le_bytes());
        fixup_cmd.extend_from_slice(&16u32.to_le_bytes());
        fixup_cmd.extend_from_slice(&((linkedit - va_base) as u32).to_le_bytes());
        fixup_cmd.extend_from_slice(&(fixups.len() as u32).to_le_bytes());

        let seg_text = seg_cmd("__TEXT", text, header_size, 1, &[]);
        let seg_prelink_text = seg_cmd(
            "__PRELINK_TEXT",
            kernel,
            kernel_header_size,
            1,
            &[("__text", kernel, kernel_header_size)],
        );
        let seg_text_exec = seg_cmd("__TEXT_EXEC", image, raw_size, 5, &[]);
        let seg_prelink_info = seg_cmd("__PRELINK_INFO", info, page as u64, 3, &[("__info", info, 64)]);
        let seg_data = seg_cmd("__DATA", data, page as u64, 3, &[]);
        let seg_linkedit = seg_cmd("__LINKEDIT", linkedit, page as u64, 1, &[]);
        let th = thread_cmd(entry);

        let outer = wrap_hdr(
            MH_FILESET,
            &[
                th.clone(),
                fixup_cmd,
                seg_text,
                seg_prelink_text,
                seg_text_exec.clone(),
                seg_prelink_info,
                seg_data.clone(),
                seg_linkedit.clone(),
                fileset_cmd,
            ],
        );
        let primary = wrap_hdr(
            2,
            &[
                seg_cmd("__TEXT", kernel, kernel_header_size, 1, &[]),
                seg_text_exec,
                seg_data,
                seg_linkedit,
                th,
            ],
        );

        let mut out = vec![0u8; (end - va_base) as usize];
        out[..outer.len()].copy_from_slice(&outer);
        out[header_size as usize..header_size as usize + primary.len()].copy_from_slice(&primary);
        let s1 = image_offset as usize;
        out[s1 + LOAD_HEADER_OFFSET..s1 + LOAD_HEADER_OFFSET + 8].copy_from_slice(LOAD_HEADER_MAGIC);
        out[s1 + LOAD_HEADER_OFFSET + 16..s1 + LOAD_HEADER_OFFSET + 24]
            .copy_from_slice(&raw_size.to_le_bytes());

        let cfg_off = s1 + 0x1000;
        out[cfg_off..cfg_off + 16].copy_from_slice(AURORA_S1_CFG_MAGIC);
        out[cfg_off + 16..cfg_off + 20].copy_from_slice(&1u32.to_le_bytes());

        let info_off = (info - va_base) as usize;
        out[info_off..info_off + 6].copy_from_slice(b"<?xml ");
        let le_off = (linkedit - va_base) as usize;
        out[le_off..le_off + fixups.len()].copy_from_slice(&fixups);

        if let Some(uuid) = esp_uuid {
            stamp_stage1_m1n1(&out, uuid).unwrap()
        } else {
            out
        }
    }

    #[test]
    fn stage1_execute_window_pads_for_m4_and_fails_closed_on_m1_to_m3() {
        let unpadded = make_synthetic_unpadded_macho(Some(ESP_UUID));
        assert!(!is_stage1_execute_window_padded(&unpadded).unwrap());

        // M1-M3 keeps unpadded as-is
        let m1_prep = prepare_stage1_for_chip(&unpadded, 0x8103).unwrap();
        assert!(!m1_prep.is_padded());

        // M4 pads __TEXT_EXEC cleanly and preserves AURORA-S1-CFG01
        let m4_prep = prepare_stage1_for_chip(&unpadded, 0x6041).unwrap();
        let Stage1Prepared::Sparse(parts) = m4_prep else {
            panic!("expected sparse execute-window padding for M4");
        };
        let expected_code = execute_window_code_size(EXECUTE_WINDOW_SIZE, EXECUTE_WINDOW_AURA_SLOT);
        assert_eq!(parts.total_len(), 0x10000 + expected_code + 3 * MACHO_PAGE);
        assert_eq!(parts.read_only_size, 0x10000 + expected_code);

        // Write sparse file and verify layout + AURORA-S1-CFG01
        let tmp = std::env::temp_dir().join(format!("os-core-ew-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let sparse_path = tmp.join("m1n1.macho");
        parts.write_sparse(&sparse_path).unwrap();
        let padded_disk = std::fs::read(&sparse_path).unwrap();
        assert_eq!(padded_disk.len() as u64, parts.total_len());
        assert!(is_stage1_execute_window_padded(&padded_disk).unwrap());
        verify_stage1_m1n1_stamped(&padded_disk, Some(ESP_UUID)).unwrap();

        // M4 receiving already-padded Mach-O keeps it as-is
        let m4_idemp = prepare_stage1_for_chip(&padded_disk, 0x8132).unwrap();
        assert!(!m4_idemp.is_padded());

        // M1-M3 receiving execute-window-padded Mach-O MUST fail closed!
        for m1_m3_chip in [0x8103u32, 0x6000, 0x6001, 0x8112, 0x6020, 0x6021, 0x8122, 0x6030, 0x6031, 0x6034] {
            let err = prepare_stage1_for_chip(&padded_disk, m1_m3_chip).unwrap_err();
            assert!(
                matches!(err, CoreError::PatchAssertion(ref msg) if msg.contains("Refusing execute-window-padded")),
                "chip 0x{m1_m3_chip:04x} should fail closed on padded Stage 1"
            );
        }

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn locate_fdt_ignores_literal_magic_inside_aura_binary() {
        let mut raw = make_synthetic_stage2("chosen.bootargs=root=PARTLABEL=os rootwait", &[]);
        // Embed a literal 0xd00dfeed inside the aura code section before bootargs/FDT
        raw[0..4].copy_from_slice(&FDT_MAGIC);
        let insp = verify_stage2_boot_bin(&raw).expect("should skip literal magic and find real FDT");
        assert!(insp.fdt_offset > 40);
        let patched = patch_stage2_boot_bin(&raw, LINUX_UUID).unwrap();
        verify_stage2_boot_bin(&patched).unwrap();
    }

    #[test]
    fn ieee_crc32_matches_standard_check_value() {
        assert_eq!(ieee_crc32(b"123456789"), 0xcbf4_3926);
    }

    #[test]
    fn stamps_and_verifies_aurora_s1_cfg01_block() {
        let mut raw = vec![0u8; 0x2000];
        let cfg_off = 0x1000;
        raw[cfg_off..cfg_off + 16].copy_from_slice(AURORA_S1_CFG_MAGIC);
        raw[cfg_off + 16..cfg_off + 20].copy_from_slice(&1u32.to_le_bytes());

        // Unstamped factory block must fail verification
        assert!(verify_stage1_m1n1_stamped(&raw, None).is_err());

        let stamped = stamp_stage1_m1n1(&raw, ESP_UUID).unwrap();
        assert_eq!(stamped.len(), raw.len());

        let target = verify_stage1_m1n1_stamped(&stamped, Some(ESP_UUID)).unwrap();
        assert_eq!(
            target,
            format!("{};m1n1/boot.bin", ESP_UUID.to_ascii_lowercase())
        );

        // Corrupting CRC32 must fail verification
        let mut bad = stamped.clone();
        bad[cfg_off + 256] ^= 0xff;
        assert!(verify_stage1_m1n1_stamped(&bad, Some(ESP_UUID)).is_err());
    }

    #[test]
    fn legacy_stackbot_fallback_skips_unaligned_rodata() {
        let mut raw = vec![0u8; 0x1000];
        // Unaligned `.rodata` string literal
        raw[0x103..0x10b].copy_from_slice(STACKBOT_MAGIC);
        // Real 8-byte aligned STACKBOT
        raw[0x400..0x408].copy_from_slice(STACKBOT_MAGIC);

        let stamped = stamp_stage1_m1n1(&raw, ESP_UUID).unwrap();
        // `.rodata` area after 0x10b must remain untouched zeros
        assert!(stamped[0x10b..0x120].iter().all(|&b| b == 0));
        // Real payload stamped at 0x408
        verify_stage1_m1n1_stamped(&stamped, Some(ESP_UUID)).unwrap();
    }

    #[test]
    fn real_bundle_m1n1_and_boot_bin_roundtrip() {
        let Some(bundle_dir) = std::env::var_os("OS_BUNDLE_TEST_DIR") else {
            assert!(
                std::env::var_os("OS_BUNDLE_REQUIRE_REAL").is_none(),
                "OS_BUNDLE_REQUIRE_REAL=1 set but OS_BUNDLE_TEST_DIR is missing (refusing to silently skip real-artifact test!)"
            );
            return;
        };
        let bundle_root = std::path::PathBuf::from(bundle_dir);
        let m1n1_path = bundle_root.join("m1n1.macho");
        let boot_path = bundle_root.join("boot.bin");

        // 1. Real Stage 1 aura-boot.macho across M1 MBP (0x8103, 0x6000, 0x6001) and M4 Max (0x6041)
        let m1n1_raw = std::fs::read(&m1n1_path)
            .unwrap_or_else(|e| panic!("failed reading {}: {e}", m1n1_path.display()));
        assert!(
            !is_stage1_execute_window_padded(&m1n1_raw).unwrap(),
            "canonical bundle m1n1.macho must be unpadded so M1-M3 and M4 both work"
        );
        let cfg_off = locate_aurora_s1_config(&m1n1_raw)
            .expect("real aura-boot.macho must contain AURORA-S1-CFG01");
        assert!(verify_stage1_m1n1_stamped(&m1n1_raw, None).is_err());

        let m1n1_stamped = stamp_stage1_m1n1(&m1n1_raw, ESP_UUID).unwrap();
        assert_eq!(m1n1_stamped.len(), m1n1_raw.len());
        // Everything outside [cfg_off..cfg_off+260] (including .rodata & __PRELINK_INFO) MUST be byte-identical!
        assert_eq!(&m1n1_stamped[..cfg_off], &m1n1_raw[..cfg_off]);
        assert_eq!(
            &m1n1_stamped[cfg_off + AURORA_S1_CFG_SIZE..],
            &m1n1_raw[cfg_off + AURORA_S1_CFG_SIZE..]
        );
        let target = verify_stage1_m1n1_stamped(&m1n1_stamped, Some(ESP_UUID)).unwrap();
        assert_eq!(
            target,
            format!("{};m1n1/boot.bin", ESP_UUID.to_ascii_lowercase())
        );

        // M1 / M1 Pro / M1 Max keep unpadded Stage 1 verbatim
        for m1_chip in [0x8103u32, 0x6000, 0x6001] {
            let prep = prepare_stage1_for_chip(&m1n1_stamped, m1_chip).unwrap();
            assert!(!prep.is_padded(), "M1 chip 0x{m1_chip:04x} must remain unpadded");
        }
        // M4 Max expands __TEXT_EXEC execute window sparsely and preserves stamped AURORA-S1-CFG01
        let Stage1Prepared::Sparse(m4_parts) =
            prepare_stage1_for_chip(&m1n1_stamped, 0x6041).unwrap()
        else {
            panic!("M4 Max (0x6041) must receive sparse CTXR execute-window padding");
        };
        let m4_materialized = m4_parts.to_vec();
        assert!(is_stage1_execute_window_padded(&m4_materialized).unwrap());
        verify_stage1_m1n1_stamped(&m4_materialized, Some(ESP_UUID)).unwrap();

        // 2. Real Stage 2 boot.bin across M1 MBP and M4 Max boards
        let boot_raw = std::fs::read(&boot_path)
            .unwrap_or_else(|e| panic!("failed reading {}: {e}", boot_path.display()));
        let orig_insp = verify_stage2_boot_bin(&boot_raw).unwrap();
        assert!(
            orig_insp.fdt_count >= 29,
            "expected multi-DTB OEM boot.bin (>=29 FDTs), got {}",
            orig_insp.fdt_count
        );
        let boot_patched = patch_stage2_boot_bin(&boot_raw, LINUX_UUID).unwrap();
        for board in ["j293", "j314s", "j316s", "j314c", "j316c", "j616c"] {
            verify_stage2_boot_bin_for_board(&boot_patched, Some(board)).unwrap();
        }
        let new_insp = verify_stage2_boot_bin(&boot_patched).unwrap();
        let prefix = &boot_patched[..new_insp.fdt_offset];
        let start = rfind_subslice(prefix, b"chosen.bootargs=").unwrap();
        let args = std::str::from_utf8(&prefix[start + b"chosen.bootargs=".len()..]).unwrap();
        let tokens: Vec<_> = args.split_whitespace().collect();
        let roots: Vec<_> = tokens.iter().filter_map(|s| s.strip_prefix("root=")).collect();
        assert_eq!(roots, [format!("PARTUUID={}", LINUX_UUID.to_ascii_lowercase())]);
        for required in ["rd.fstab=no", "rootfstype=ext4", "rootflags=noatime", "rw"] {
            assert!(tokens.contains(&required), "missing {required} after stamping");
        }
        assert_eq!(new_insp.fdt_offset % 8, 0);
        assert_eq!(new_insp.fdt_totalsize, orig_insp.fdt_totalsize);
        assert_eq!(new_insp.fdt_count, orig_insp.fdt_count);
        assert_eq!(
            &boot_patched[new_insp.image_gz_offset..new_insp.image_gz_offset + 3],
            &GZIP_MAGIC
        );
    }

    #[test]
    fn patch_stage2_boot_bin_enforces_8_byte_fdt_alignment_across_all_remainders() {
        for extra_len in 0..16usize {
            let filler = "x".repeat(extra_len);
            let bootargs = format!(
                "chosen.bootargs=root=PARTLABEL=os rootfstype=ext4 rw quiet extra={filler}"
            );
            let raw = make_synthetic_stage2(&bootargs, &[]);
            let patched = patch_stage2_boot_bin(&raw, LINUX_UUID).unwrap();
            let insp = verify_stage2_boot_bin(&patched).unwrap();
            assert_eq!(
                insp.fdt_offset % 8,
                0,
                "patched FDT offset 0x{:x} must be 8-byte aligned for extra_len={extra_len}",
                insp.fdt_offset
            );
            assert_eq!(
                &patched[insp.image_gz_offset..insp.image_gz_offset + 3],
                &GZIP_MAGIC
            );
        }
    }
}
