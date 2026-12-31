use crate::error::{CoreError, Result};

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
    pub image_gz_offset: usize,
}

/// Locates the embedded FDT (`0xd00dfeed`) and returns `(fdt_offset, fdt_totalsize)`.
///
/// Validates 4-byte alignment, header size (`>= 40`), FDT version (`16..=17`), and
/// `off_dt_struct < totalsize` so a literal `0xd00dfeed` inside `aura.bin` cannot false-match.
pub fn locate_fdt(data: &[u8]) -> Result<(usize, usize)> {
    let mut search_from = 0;
    while let Some(rel) = find_subslice(&data[search_from..], &FDT_MAGIC) {
        let off = search_from + rel;
        if off % 4 == 0 && off + 40 <= data.len() {
            let totalsize =
                u32::from_be_bytes([data[off + 4], data[off + 5], data[off + 6], data[off + 7]])
                    as usize;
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
                && off.saturating_add(totalsize) <= data.len()
                && off_dt_struct >= 40
                && off_dt_struct < totalsize
                && (16..=17).contains(&version)
            {
                return Ok((off, totalsize));
            }
        }
        search_from = off + 1;
    }

    Err(CoreError::PatchAssertion(
        "Stage 2 boot.bin missing valid FDT magic (`0xd00dfeed`)".into(),
    ))
}

/// Verifies all Stage 2 `boot.bin` invariants (hurdles #9, #10, #11):
/// 1. `FDT: GPU: T6041` exists before FDT (`ESP_STAGE2=1`).
/// 2. `71F140DC-F18D-31B3-9772-537A5CC8400D` exists before FDT (27.2.1 `26B131` DCP UUID).
/// 3. `0xd00dfeed` FDT magic present and 4-byte aligned.
/// 4. **0 padding bytes** between FDT and `Image.gz` (`0x1f 0x8b 0x08` immediately at `fdt_off + fdt_totalsize`).
pub fn verify_stage2_boot_bin(data: &[u8]) -> Result<Stage2Inspection> {
    let (fdt_off, fdt_totalsize) = locate_fdt(data)?;

    if &data[fdt_off..fdt_off + 4] != &FDT_MAGIC {
        return Err(CoreError::PatchAssertion("FDT magic mismatch".into()));
    }

    if fdt_off % 4 != 0 {
        return Err(CoreError::PatchAssertion(format!(
            "FDT offset 0x{fdt_off:x} is not 4-byte aligned"
        )));
    }

    let pre_fdt = &data[..fdt_off];
    let has_stage2_gpu = find_subslice(pre_fdt, REQUIRED_GPU_MARKER).is_some()
        || (find_subslice(pre_fdt, AURA_STAGE2_VERSION_MARKER).is_some()
            && find_subslice(pre_fdt, FDT_GPU_PREFIX_MARKER).is_some()
            && find_subslice(pre_fdt, T6041_MARKER).is_some());
    if !has_stage2_gpu {
        return Err(CoreError::PatchAssertion(
            "Stage 2 boot.bin missing `FDT: GPU: T6041` or `aurora,aura-stage2-version`+`T6041` before FDT (aura built without ESP_STAGE2=1!)"
                .into(),
        ));
    }

    if find_subslice(pre_fdt, REQUIRED_DCP_27_2_1_UUID).is_none() {
        return Err(CoreError::PatchAssertion(
            "Stage 2 boot.bin missing macOS 27.2.1 DCP UUID `71F140DC-F18D-31B3-9772-537A5CC8400D` before FDT"
                .into(),
        ));
    }

    let image_gz_offset = fdt_off + fdt_totalsize;
    if image_gz_offset + GZIP_MAGIC.len() > data.len() {
        return Err(CoreError::PatchAssertion(format!(
            "Stage 2 boot.bin truncated after FDT (fdt_off=0x{fdt_off:x}, fdt_totalsize=0x{fdt_totalsize:x}, len=0x{:x})",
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
        fdt_offset: fdt_off,
        fdt_totalsize,
        image_gz_offset,
    })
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
        // Pad the single bootargs line with trailing spaces before `\n` so `fdt_off % 4 == 0`.
        let unpadded_end = line_start + rebuilt_block.len() + 1; // +1 for `\n`
        let pad = (4 - (unpadded_end % 4)) % 4;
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
        let pad = (4 - (unpadded_end % 4)) % 4;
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
        let mut buf = Vec::new();
        // Simulated Stage 2 aura binary containing required markers
        buf.extend_from_slice(b"AURA_STAGE2_HEADER__");
        buf.extend_from_slice(REQUIRED_GPU_MARKER);
        buf.extend_from_slice(b"__DCP_ALLOWLIST__");
        buf.extend_from_slice(REQUIRED_DCP_27_2_1_UUID);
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

        // Minimal 64-byte FDT header with valid off_dt_struct=40 and version=17
        let fdt_size: u32 = 64;
        let mut fdt = vec![0u8; fdt_size as usize];
        fdt[0..4].copy_from_slice(&FDT_MAGIC);
        fdt[4..8].copy_from_slice(&fdt_size.to_be_bytes());
        fdt[8..12].copy_from_slice(&40u32.to_be_bytes()); // off_dt_struct
        fdt[20..24].copy_from_slice(&17u32.to_be_bytes()); // version
        fdt[24..28].copy_from_slice(&16u32.to_be_bytes()); // last_comp_version
        buf.extend_from_slice(&fdt);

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
    fn rejects_stage2_missing_gpu_marker_or_dcp_uuid() {
        // Hurdle #10: missing FDT: GPU: T6041
        let mut no_gpu = make_synthetic_stage2("chosen.bootargs=root=PARTLABEL=os", &[]);
        let pos = find_subslice(&no_gpu, REQUIRED_GPU_MARKER).unwrap();
        no_gpu[pos..pos + REQUIRED_GPU_MARKER.len()].fill(b'X');
        let err = verify_stage2_boot_bin(&no_gpu).unwrap_err();
        assert!(matches!(err, CoreError::PatchAssertion(msg) if msg.contains("ESP_STAGE2=1")));

        // Hurdle #11: missing 27.2.1 DCP UUID
        let mut no_dcp = make_synthetic_stage2("chosen.bootargs=root=PARTLABEL=os", &[]);
        let pos2 = find_subslice(&no_dcp, REQUIRED_DCP_27_2_1_UUID).unwrap();
        no_dcp[pos2..pos2 + REQUIRED_DCP_27_2_1_UUID.len()].fill(b'0');
        let err2 = verify_stage2_boot_bin(&no_dcp).unwrap_err();
        assert!(matches!(err2, CoreError::PatchAssertion(msg) if msg.contains("71F140DC")));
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
            return;
        };
        let bundle_root = std::path::PathBuf::from(bundle_dir);
        let m1n1_path = bundle_root.join("m1n1.macho");
        let boot_path = bundle_root.join("boot.bin");

        // 1. Real Stage 1 aura-boot.macho
        let m1n1_raw = std::fs::read(m1n1_path).unwrap();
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

        // 2. Real Stage 2 boot.bin
        let boot_raw = std::fs::read(boot_path).unwrap();
        let orig_insp = verify_stage2_boot_bin(&boot_raw).unwrap();
        let boot_patched = patch_stage2_boot_bin(&boot_raw, LINUX_UUID).unwrap();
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
        assert_eq!(new_insp.fdt_offset % 4, 0);
        assert_eq!(new_insp.fdt_totalsize, orig_insp.fdt_totalsize);
        assert_eq!(
            &boot_patched[new_insp.image_gz_offset..new_insp.image_gz_offset + 3],
            &GZIP_MAGIC
        );
    }
}
