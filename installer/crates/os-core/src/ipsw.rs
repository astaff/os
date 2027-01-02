use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::io::Read;
use std::path::Path;
use std::process::Command;

use base64::Engine;
use flate2::read::DeflateDecoder;
use hpke::aead::AesGcm256;
use hpke::kdf::HkdfSha256;
use hpke::kem::DhP256HkdfSha256;
use hpke::{Deserializable, OpModeR};
use p256::pkcs8::DecodePrivateKey;
use plist::{Dictionary, Value};
use serde::Deserialize;

use crate::error::{CoreError, Result};

/// Official Apple CDN URL for macOS 27.2.1 (`26B131`) Universal Mac IPSW.
pub const IPSW_26B131_URL: &str = "https://updates.cdn-apple.com/2026FallFCS/c202a724-db7e-4d56-917b-110aa0226507/UniversalMac_27.2.1_26B131_Restore.ipsw";

pub const J616CAP_BOARD_ID: &str = "0x06";
pub const J616CAP_CHIP_ID: &str = "0x6041";
pub const J616CAP_DEVICE_CLASS: &str = "j616cap";
pub const J616CAP_VARIANT: &str = "macOS Customer";
pub const J616CAP_RESTORE_BEHAVIOR: &str = "Erase";

const ZIP_LOCAL_HEADER_SIG: u32 = 0x0403_4b50;
const ZIP_CENTRAL_DIR_SIG: u32 = 0x0201_4b50;
const ZIP_EOCD_SIG: u32 = 0x0605_4b50;
const ZIP64_EOCD_LOCATOR_SIG: u32 = 0x0706_4b50;
const ZIP64_EOCD_SIG: u32 = 0x0606_4b50;

/// Abstraction over HTTP `Range` requests so ZIP64 IPSW parsing is 100% unit-testable offline.
pub trait RangeReader {
    fn content_length(&self) -> Result<u64>;
    fn read_range(&self, start: u64, end_inclusive: u64) -> Result<Vec<u8>>;
    fn download_range_to_file(&self, start: u64, end_inclusive: u64, dest: &Path) -> Result<()>;
}

/// Production `RangeReader` backed by `/usr/bin/curl` (built-in on macOS & Linux,
/// handles Apple CDN TLS, HTTP/2, 301 redirects, and `206 Partial Content` with zero C/TLS crate bloat).
pub struct CurlRangeReader {
    url: String,
    length: u64,
}

impl CurlRangeReader {
    pub fn open(url: &str) -> Result<Self> {
        let output = Command::new("curl")
            .args([
                "-fsSLI",
                "--retry",
                "3",
                "-r",
                "0-0",
                url,
            ])
            .output()?;
        if !output.status.success() {
            return Err(CoreError::CommandFailed {
                cmd: format!("curl -fsSLI -r 0-0 {url}"),
                status: output.status.code(),
                stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
            });
        }
        let headers = String::from_utf8_lossy(&output.stdout);
        let length = parse_total_length_from_headers(&headers).ok_or_else(|| {
            CoreError::Manifest(format!(
                "could not determine Content-Length / Content-Range total for {url}"
            ))
        })?;
        Ok(Self {
            url: url.to_string(),
            length,
        })
    }

    pub fn url(&self) -> &str {
        &self.url
    }
}

impl RangeReader for CurlRangeReader {
    fn content_length(&self) -> Result<u64> {
        Ok(self.length)
    }

    fn read_range(&self, start: u64, end_inclusive: u64) -> Result<Vec<u8>> {
        let range = format!("{start}-{end_inclusive}");
        let output = Command::new("curl")
            .args(["-fsSL", "--retry", "3", "-r", &range, &self.url])
            .output()?;
        if !output.status.success() {
            return Err(CoreError::CommandFailed {
                cmd: format!("curl -fsSL -r {range} {}", self.url),
                status: output.status.code(),
                stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
            });
        }
        Ok(output.stdout)
    }

    fn download_range_to_file(&self, start: u64, end_inclusive: u64, dest: &Path) -> Result<()> {
        if let Some(parent) = dest.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let range = format!("{start}-{end_inclusive}");
        let output = Command::new("curl")
            .args([
                "-fsSL",
                "--retry",
                "3",
                "-r",
                &range,
                "-o",
                &dest.to_string_lossy(),
                &self.url,
            ])
            .output()?;
        if !output.status.success() {
            return Err(CoreError::CommandFailed {
                cmd: format!("curl -fsSL -r {range} -o {} {}", dest.display(), self.url),
                status: output.status.code(),
                stderr: String::from_utf8_lossy(&output.stderr).trim().to_string(),
            });
        }
        Ok(())
    }
}

fn parse_total_length_from_headers(headers: &str) -> Option<u64> {
    let mut content_length = None;
    for line in headers.lines() {
        let lower = line.to_ascii_lowercase();
        if let Some(rest) = lower.strip_prefix("content-range:") {
            // e.g. "bytes 0-0/25595954706"
            if let Some((_, total_str)) = rest.rsplit_once('/') {
                if let Ok(total) = total_str.trim().parse::<u64>() {
                    return Some(total);
                }
            }
        } else if let Some(rest) = lower.strip_prefix("content-length:") {
            if let Ok(len) = rest.trim().parse::<u64>() {
                content_length = Some(len);
            }
        }
    }
    content_length
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ZipEntry {
    pub name: String,
    pub compression_method: u16,
    pub compressed_size: u64,
    pub uncompressed_size: u64,
    pub local_header_offset: u64,
}

/// Remote ZIP64 archive reader using only HTTP `Range` requests.
pub struct RemoteZip<R: RangeReader> {
    reader: R,
    entries: HashMap<String, ZipEntry>,
}

impl<R: RangeReader> RemoteZip<R> {
    /// Opens a remote ZIP/ZIP64 archive by fetching only its tail (<= 64 KiB) and Central Directory.
    pub fn open(reader: R) -> Result<Self> {
        let total_len = reader.content_length()?;
        if total_len < 22 {
            return Err(CoreError::Manifest("IPSW archive too small to be a ZIP".into()));
        }

        let tail_size = total_len.min(65536 + 22);
        let tail_start = total_len - tail_size;
        let tail = reader.read_range(tail_start, total_len - 1)?;

        // Scan backwards for EOCD signature `0x06054b50`
        let eocd_rel = (0..=tail.len().saturating_sub(22))
            .rev()
            .find(|&i| read_u32_le(&tail, i) == ZIP_EOCD_SIG)
            .ok_or_else(|| CoreError::Manifest("ZIP EOCD signature not found in IPSW tail".into()))?;

        let mut cd_size = read_u32_le(&tail, eocd_rel + 12) as u64;
        let mut cd_offset = read_u32_le(&tail, eocd_rel + 16) as u64;

        // Check for ZIP64 EOCD Locator immediately before EOCD (20 bytes)
        if eocd_rel >= 20 && read_u32_le(&tail, eocd_rel - 20) == ZIP64_EOCD_LOCATOR_SIG {
            let z64_eocd_off = read_u64_le(&tail, eocd_rel - 12);
            let z64_buf = reader.read_range(z64_eocd_off, z64_eocd_off + 55)?;
            if z64_buf.len() < 56 || read_u32_le(&z64_buf, 0) != ZIP64_EOCD_SIG {
                return Err(CoreError::Manifest("invalid ZIP64 EOCD record".into()));
            }
            cd_size = read_u64_le(&z64_buf, 40);
            cd_offset = read_u64_le(&z64_buf, 48);
        }

        if cd_size == 0 || cd_offset.saturating_add(cd_size) > total_len {
            return Err(CoreError::Manifest(format!(
                "invalid ZIP Central Directory bounds: offset={cd_offset}, size={cd_size}, total={total_len}"
            )));
        }

        let cd = reader.read_range(cd_offset, cd_offset + cd_size - 1)?;
        let entries = parse_central_directory(&cd)?;
        Ok(Self { reader, entries })
    }

    pub fn entry(&self, name: &str) -> Option<&ZipEntry> {
        self.entries.get(name)
    }

    pub fn entry_names_with_prefix(&self, prefix: &str) -> Vec<String> {
        let mut names: Vec<String> = self
            .entries
            .keys()
            .filter(|k| k.starts_with(prefix) && !k.ends_with('/'))
            .cloned()
            .collect();
        names.sort();
        names
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Computes the exact byte range `(data_start, data_end_inclusive)` for a ZIP entry's payload.
    fn entry_data_range(&self, entry: &ZipEntry) -> Result<(u64, u64)> {
        let hdr = self
            .reader
            .read_range(entry.local_header_offset, entry.local_header_offset + 29)?;
        if hdr.len() < 30 || read_u32_le(&hdr, 0) != ZIP_LOCAL_HEADER_SIG {
            return Err(CoreError::Manifest(format!(
                "invalid ZIP local file header for `{}` at 0x{:x}",
                entry.name, entry.local_header_offset
            )));
        }
        let fname_len = read_u16_le(&hdr, 26) as u64;
        let extra_len = read_u16_le(&hdr, 28) as u64;
        let data_start = entry.local_header_offset + 30 + fname_len + extra_len;
        if entry.compressed_size == 0 {
            return Ok((data_start, data_start));
        }
        Ok((data_start, data_start + entry.compressed_size - 1))
    }

    /// Extracts an entry into memory (supports STORE=0 and DEFLATE=8).
    pub fn extract_bytes(&self, name: &str) -> Result<Vec<u8>> {
        let entry = self
            .entries
            .get(name)
            .ok_or_else(|| CoreError::Manifest(format!("IPSW entry not found: `{name}`")))?;
        if entry.compressed_size == 0 {
            return Ok(Vec::new());
        }
        let (start, end) = self.entry_data_range(entry)?;
        let compressed = self.reader.read_range(start, end)?;

        match entry.compression_method {
            0 => Ok(compressed),
            8 => {
                let mut decoder = DeflateDecoder::new(&compressed[..]);
                let mut out = Vec::with_capacity(entry.uncompressed_size as usize);
                decoder.read_to_end(&mut out)?;
                Ok(out)
            }
            m => Err(CoreError::Manifest(format!(
                "unsupported ZIP compression method {m} for `{name}`"
            ))),
        }
    }

    /// Streams a `STORE` (method 0) entry directly to `dest` via HTTP Range without buffering in RAM
    /// (used for the 1.22 GiB `022-22150-178.dmg.aea` BaseSystem image).
    pub fn stream_store_entry_to_file(&self, name: &str, dest: &Path) -> Result<()> {
        let entry = self
            .entries
            .get(name)
            .ok_or_else(|| CoreError::Manifest(format!("IPSW entry not found: `{name}`")))?;
        if entry.compression_method != 0 {
            // Small compressed entries can fall back to extract_bytes -> write
            let bytes = self.extract_bytes(name)?;
            if let Some(parent) = dest.parent() {
                std::fs::create_dir_all(parent)?;
            }
            std::fs::write(dest, bytes)?;
            return Ok(());
        }
        let (start, end) = self.entry_data_range(entry)?;
        self.reader.download_range_to_file(start, end, dest)
    }
}

fn parse_central_directory(cd: &[u8]) -> Result<HashMap<String, ZipEntry>> {
    let mut entries = HashMap::new();
    let mut pos = 0usize;

    while pos + 46 <= cd.len() {
        if read_u32_le(cd, pos) != ZIP_CENTRAL_DIR_SIG {
            break;
        }
        let method = read_u16_le(cd, pos + 10);
        let mut comp_size = read_u32_le(cd, pos + 20) as u64;
        let mut uncomp_size = read_u32_le(cd, pos + 24) as u64;
        let fname_len = read_u16_le(cd, pos + 28) as usize;
        let extra_len = read_u16_le(cd, pos + 30) as usize;
        let comment_len = read_u16_le(cd, pos + 32) as usize;
        let mut local_off = read_u32_le(cd, pos + 42) as u64;

        let name_start = pos + 46;
        let extra_start = name_start + fname_len;
        let next_pos = extra_start + extra_len + comment_len;
        if next_pos > cd.len() {
            return Err(CoreError::Manifest("truncated ZIP central directory entry".into()));
        }

        let name = String::from_utf8_lossy(&cd[name_start..extra_start]).into_owned();

        // Parse ZIP64 Extended Information Extra Field (header ID 0x0001)
        let extra = &cd[extra_start..extra_start + extra_len];
        let mut ep = 0usize;
        while ep + 4 <= extra.len() {
            let tag = read_u16_le(extra, ep);
            let sz = read_u16_le(extra, ep + 2) as usize;
            let body_start = ep + 4;
            if body_start + sz > extra.len() {
                break;
            }
            if tag == 0x0001 {
                let mut cur = body_start;
                if uncomp_size == 0xffff_ffff && cur + 8 <= body_start + sz {
                    uncomp_size = read_u64_le(extra, cur);
                    cur += 8;
                }
                if comp_size == 0xffff_ffff && cur + 8 <= body_start + sz {
                    comp_size = read_u64_le(extra, cur);
                    cur += 8;
                }
                if local_off == 0xffff_ffff && cur + 8 <= body_start + sz {
                    local_off = read_u64_le(extra, cur);
                }
            }
            ep = body_start + sz;
        }

        entries.insert(
            name.clone(),
            ZipEntry {
                name,
                compression_method: method,
                compressed_size: comp_size,
                uncompressed_size: uncomp_size,
                local_header_offset: local_off,
            },
        );
        pos = next_pos;
    }

    Ok(entries)
}

fn read_u16_le(b: &[u8], off: usize) -> u16 {
    u16::from_le_bytes([b[off], b[off + 1]])
}
fn read_u32_le(b: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([b[off], b[off + 1], b[off + 2], b[off + 3]])
}
fn read_u64_le(b: &[u8], off: usize) -> u64 {
    u64::from_le_bytes([
        b[off],
        b[off + 1],
        b[off + 2],
        b[off + 3],
        b[off + 4],
        b[off + 5],
        b[off + 6],
        b[off + 7],
    ])
}

/// Identity query for matching an Apple Silicon Mac in `BuildManifest.plist`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MacIdentityQuery {
    pub board_id: String,
    pub chip_id: String,
    pub device_class: String,
    pub variant: String,
    pub restore_behavior: String,
}

impl MacIdentityQuery {
    pub fn new(
        board_id: impl Into<String>,
        chip_id: impl Into<String>,
        device_class: impl Into<String>,
    ) -> Self {
        Self {
            board_id: board_id.into(),
            chip_id: chip_id.into(),
            device_class: device_class.into(),
            variant: J616CAP_VARIANT.to_string(),
            restore_behavior: J616CAP_RESTORE_BEHAVIOR.to_string(),
        }
    }

    pub fn j616cap() -> Self {
        Self::new(J616CAP_BOARD_ID, J616CAP_CHIP_ID, J616CAP_DEVICE_CLASS)
    }
}

fn parse_manifest_id(raw: &str) -> Option<u32> {
    let t = raw.trim();
    if let Some(hex) = t.strip_prefix("0x").or_else(|| t.strip_prefix("0X")) {
        u32::from_str_radix(hex, 16).ok()
    } else {
        t.parse::<u32>().ok()
    }
}

fn ids_match(lhs: &str, rhs: &str) -> bool {
    match (parse_manifest_id(lhs), parse_manifest_id(rhs)) {
        (Some(a), Some(b)) => a == b,
        _ => lhs.trim().eq_ignore_ascii_case(rhs.trim()),
    }
}

/// Result of matching a target Mac identity inside `BuildManifest.plist`.
#[derive(Debug, Clone)]
pub struct MatchedManifest {
    /// Rewritten XML `BuildManifest.plist` containing ONLY the matched identity.
    pub pruned_manifest_xml: Vec<u8>,
    /// Deduplicated component paths to extract into `<Preboot>/<VGID>/Restore/<path>`.
    pub component_paths: Vec<String>,
    /// Path of the AEA1-encrypted `BaseSystem` DMG inside the IPSW (e.g. `022-22150-178.dmg.aea`).
    pub base_system_path: String,
}

const SKIP_MANIFEST_KEYS: &[&str] = &[
    "BaseSystem",
    "OS",
    "Ap,SystemVolumeCanonicalMetadata",
    "RestoreRamDisk",
    "RestoreTrustCache",
];

/// Parses `BuildManifest.plist`, selects the identity matching `query` (`ApBoardID`, `ApChipID`,
/// `Info.DeviceClass`, `Info.Variant`, `Info.RestoreBehavior`), returns the pruned
/// `BuildManifest.plist` XML, deduplicated firmware component paths, and `BaseSystem` path.
pub fn select_target_identity(
    manifest_bytes: &[u8],
    query: &MacIdentityQuery,
) -> Result<MatchedManifest> {
    let val = Value::from_reader(std::io::Cursor::new(manifest_bytes))
        .map_err(|e| CoreError::Manifest(format!("failed parsing BuildManifest.plist: {e}")))?;
    let root = val
        .as_dictionary()
        .ok_or_else(|| CoreError::Manifest("BuildManifest.plist root is not a dict".into()))?;
    let identities = root
        .get("BuildIdentities")
        .and_then(|v| v.as_array())
        .ok_or_else(|| CoreError::Manifest("BuildManifest.plist missing BuildIdentities".into()))?;

    let matched = identities
        .iter()
        .find(|id| {
            let Some(d) = id.as_dictionary() else {
                return false;
            };
            let board_ok = d
                .get("ApBoardID")
                .and_then(|v| v.as_string())
                .map(|s| ids_match(s, &query.board_id))
                .unwrap_or(false);
            let chip_ok = d
                .get("ApChipID")
                .and_then(|v| v.as_string())
                .map(|s| ids_match(s, &query.chip_id))
                .unwrap_or(false);
            let info = d.get("Info").and_then(|v| v.as_dictionary());
            let dev_ok = info
                .and_then(|i| i.get("DeviceClass"))
                .and_then(|v| v.as_string())
                .map(|s| s.eq_ignore_ascii_case(&query.device_class))
                .unwrap_or(false);
            let var_ok = info
                .and_then(|i| i.get("Variant"))
                .and_then(|v| v.as_string())
                .map(|s| s == query.variant)
                .unwrap_or(false);
            let beh_ok = info
                .and_then(|i| i.get("RestoreBehavior"))
                .and_then(|v| v.as_string())
                .map(|s| s == query.restore_behavior)
                .unwrap_or(false);
            board_ok && chip_ok && dev_ok && var_ok && beh_ok
        })
        .ok_or_else(|| {
            CoreError::Manifest(format!(
                "BuildManifest.plist has no matching {} ({}/{} {} {}) identity",
                query.device_class,
                query.board_id,
                query.chip_id,
                query.variant,
                query.restore_behavior
            ))
        })?;

    let manifest_dict = matched
        .as_dictionary()
        .and_then(|d| d.get("Manifest"))
        .and_then(|v| v.as_dictionary())
        .ok_or_else(|| CoreError::Manifest("matched BuildIdentity missing Manifest dict".into()))?;

    let base_system_path = manifest_dict
        .get("BaseSystem")
        .and_then(|v| v.as_dictionary())
        .and_then(|d| d.get("Info"))
        .and_then(|v| v.as_dictionary())
        .and_then(|i| i.get("Path"))
        .and_then(|v| v.as_string())
        .ok_or_else(|| CoreError::Manifest("matched BuildIdentity missing BaseSystem.Info.Path".into()))?
        .to_string();

    let mut unique_paths = BTreeSet::new();
    for (k, v) in manifest_dict {
        if SKIP_MANIFEST_KEYS.contains(&k.as_str()) || k.starts_with("Cryptex") {
            continue;
        }
        if let Some(p) = v
            .as_dictionary()
            .and_then(|d| d.get("Info"))
            .and_then(|v| v.as_dictionary())
            .and_then(|i| i.get("Path"))
            .and_then(|v| v.as_string())
        {
            if !p.is_empty() {
                unique_paths.insert(p.to_string());
            }
        }
    }

    // Rewrite BuildManifest.plist with ONLY the single matched identity
    let mut pruned_root: Dictionary = root.clone();
    pruned_root.insert("BuildIdentities".to_string(), Value::Array(vec![matched.clone()]));
    let mut pruned_xml = Vec::new();
    Value::Dictionary(pruned_root)
        .to_writer_xml(&mut pruned_xml)
        .map_err(|e| CoreError::Manifest(format!("failed serializing pruned BuildManifest: {e}")))?;

    Ok(MatchedManifest {
        pruned_manifest_xml: pruned_xml,
        component_paths: unique_paths.into_iter().collect(),
        base_system_path,
    })
}

/// Compatibility helper selecting the `j616cap` identity from `BuildManifest.plist`.
pub fn select_j616cap_identity(manifest_bytes: &[u8]) -> Result<MatchedManifest> {
    select_target_identity(manifest_bytes, &MacIdentityQuery::j616cap())
}

/// Parsed Apple Encrypted Archive (`AEA1`, profile 1) authentication header metadata.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Aea1AuthInfo {
    pub fcs_key_url: String,
    pub enc_request: Vec<u8>,
    pub wrapped_key: Vec<u8>,
}

#[derive(Deserialize)]
struct FcsResponseJson {
    #[serde(rename = "enc-request")]
    enc_request: String,
    #[serde(rename = "wrapped-key")]
    wrapped_key: String,
}

/// Parses an `AEA1` profile 1 header (offset 0: `"AEA1"`, offset 4: u32 LE `profile == 1`,
/// offset 8: u32 LE `auth_len`, offset 12..`12+auth_len`: `[u32 LE entry_len][key\0][value]`).
pub fn parse_aea1_auth_data(header_bytes: &[u8]) -> Result<Aea1AuthInfo> {
    if header_bytes.len() < 12 || &header_bytes[0..4] != b"AEA1" {
        return Err(CoreError::Manifest("invalid AEA1 magic header".into()));
    }
    let profile = read_u32_le(header_bytes, 4);
    if profile != 1 {
        return Err(CoreError::Manifest(format!(
            "unsupported AEA1 profile {profile} (expected 1)"
        )));
    }
    let auth_len = read_u32_le(header_bytes, 8) as usize;
    if 12 + auth_len > header_bytes.len() {
        return Err(CoreError::Manifest(format!(
            "AEA1 auth data truncated (need {}, have {})",
            12 + auth_len,
            header_bytes.len()
        )));
    }

    let auth = &header_bytes[12..12 + auth_len];
    let mut fields: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let mut pos = 0usize;
    while pos + 4 <= auth.len() {
        let entry_len = read_u32_le(auth, pos) as usize;
        if entry_len < 5 || pos + entry_len > auth.len() {
            break;
        }
        let body = &auth[pos + 4..pos + entry_len];
        if let Some(nul) = body.iter().position(|&b| b == 0) {
            let key = String::from_utf8_lossy(&body[..nul]).into_owned();
            let val = body[nul + 1..].to_vec();
            fields.insert(key, val);
        }
        pos += entry_len;
    }

    let fcs_key_url = fields
        .get("com.apple.wkms.fcs-key-url")
        .map(|v| String::from_utf8_lossy(v).trim().to_string())
        .ok_or_else(|| CoreError::Manifest("AEA1 header missing com.apple.wkms.fcs-key-url".into()))?;
    let fcs_resp_bytes = fields
        .get("com.apple.wkms.fcs-response")
        .ok_or_else(|| CoreError::Manifest("AEA1 header missing com.apple.wkms.fcs-response".into()))?;

    let fcs_resp: FcsResponseJson = serde_json::from_slice(fcs_resp_bytes)
        .map_err(|e| CoreError::Manifest(format!("invalid com.apple.wkms.fcs-response JSON: {e}")))?;

    let b64 = base64::engine::general_purpose::STANDARD;
    let enc_request = b64
        .decode(fcs_resp.enc_request.trim())
        .map_err(|e| CoreError::Manifest(format!("invalid base64 enc-request: {e}")))?;
    let wrapped_key = b64
        .decode(fcs_resp.wrapped_key.trim())
        .map_err(|e| CoreError::Manifest(format!("invalid base64 wrapped-key: {e}")))?;

    Ok(Aea1AuthInfo {
        fcs_key_url,
        enc_request,
        wrapped_key,
    })
}

/// Unwraps the 32-byte symmetric AEA1 key using HPKE Base mode
/// (`DHKEM(P-256, HKDF-SHA256)`, `HKDF-SHA256`, `AES-256-GCM`, `info = b""`)
/// with Apple's PKCS#8 P-256 PEM private key.
pub fn unwrap_aea1_key_hpke(
    pkcs8_pem: &str,
    enc_request: &[u8],
    wrapped_key: &[u8],
) -> Result<[u8; 32]> {
    let secret_key = p256::SecretKey::from_pkcs8_pem(pkcs8_pem.trim())
        .map_err(|e| CoreError::Manifest(format!("failed parsing P-256 PKCS#8 PEM: {e}")))?;
    let raw_scalar = secret_key.to_bytes();

    let sk_r = <DhP256HkdfSha256 as hpke::Kem>::PrivateKey::from_bytes(&raw_scalar)
        .map_err(|e| CoreError::Manifest(format!("invalid HPKE P-256 private key: {e}")))?;
    let encapped = <DhP256HkdfSha256 as hpke::Kem>::EncappedKey::from_bytes(enc_request)
        .map_err(|e| CoreError::Manifest(format!("invalid HPKE enc-request: {e}")))?;

    let mut ctx = hpke::setup_receiver::<AesGcm256, HkdfSha256, DhP256HkdfSha256>(
        &OpModeR::Base,
        &sk_r,
        &encapped,
        b"",
    )
    .map_err(|e| CoreError::Manifest(format!("HPKE setup_receiver failed: {e}")))?;

    let plaintext = ctx
        .open(wrapped_key, b"")
        .map_err(|e| CoreError::Manifest(format!("HPKE AES-256-GCM unwrap failed: {e}")))?;

    let key: [u8; 32] = plaintext.try_into().map_err(|_| {
        CoreError::Manifest("unwrapped AEA1 symmetric key is not 32 bytes".into())
    })?;
    Ok(key)
}

/// Decrypts an `AEA1` `.dmg.aea` file on macOS using `/usr/bin/aea` + live HPKE key unwrap,
/// and verifies the UDIF `koly` trailer at `output.len() - 512`.
pub fn decrypt_aea1_basesystem(input_aea: &Path, output_dmg: &Path) -> Result<()> {
    // Read first 64 KiB of input_aea to parse AEA1 auth header
    let mut f = std::fs::File::open(input_aea)?;
    let mut hdr = vec![0u8; 65536];
    let n = f.read(&mut hdr)?;
    hdr.truncate(n);

    let auth = parse_aea1_auth_data(&hdr)?;

    // Fetch Apple's public FCS P-256 PKCS#8 PEM key (following 301 redirect)
    let key_out = Command::new("curl")
        .args(["-fsSL", "--retry", "3", &auth.fcs_key_url])
        .output()?;
    if !key_out.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("curl -fsSL {}", auth.fcs_key_url),
            status: key_out.status.code(),
            stderr: String::from_utf8_lossy(&key_out.stderr).trim().to_string(),
        });
    }
    let pem = String::from_utf8_lossy(&key_out.stdout);
    let sym_key = unwrap_aea1_key_hpke(&pem, &auth.enc_request, &auth.wrapped_key)?;
    let key_b64 = base64::engine::general_purpose::STANDARD.encode(sym_key);

    let aea_out = Command::new("/usr/bin/aea")
        .args([
            "decrypt",
            "-i",
            &input_aea.to_string_lossy(),
            "-o",
            &output_dmg.to_string_lossy(),
            "-key-value",
            &format!("base64:{key_b64}"),
        ])
        .output()?;
    if !aea_out.status.success() {
        return Err(CoreError::CommandFailed {
            cmd: format!("/usr/bin/aea decrypt -i {} -o {}", input_aea.display(), output_dmg.display()),
            status: aea_out.status.code(),
            stderr: String::from_utf8_lossy(&aea_out.stderr).trim().to_string(),
        });
    }

    // Verify UDIF `koly` trailer at `len - 512`
    verify_udif_koly_trailer(output_dmg)
}

/// Verifies that a decrypted DMG has the 4-byte UDIF `koly` signature at `size - 512`.
pub fn verify_udif_koly_trailer(dmg_path: &Path) -> Result<()> {
    use std::io::{Seek, SeekFrom};
    let mut f = std::fs::File::open(dmg_path)?;
    let len = f.metadata()?.len();
    if len < 512 {
        return Err(CoreError::Manifest(format!(
            "decrypted BaseSystem DMG too small ({len} bytes)"
        )));
    }
    f.seek(SeekFrom::End(-512))?;
    let mut magic = [0u8; 4];
    f.read_exact(&mut magic)?;
    if &magic != b"koly" {
        return Err(CoreError::Manifest(format!(
            "decrypted BaseSystem DMG missing UDIF `koly` trailer at len-512 (got {:?})",
            magic
        )));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::write::DeflateEncoder;
    use flate2::Compression;
    use hpke::Serializable;
    use p256::pkcs8::EncodePrivateKey;
    use std::io::Write;

    struct SliceRangeReader {
        data: Vec<u8>,
    }

    impl RangeReader for SliceRangeReader {
        fn content_length(&self) -> Result<u64> {
            Ok(self.data.len() as u64)
        }
        fn read_range(&self, start: u64, end_inclusive: u64) -> Result<Vec<u8>> {
            Ok(self.data[start as usize..=end_inclusive as usize].to_vec())
        }
        fn download_range_to_file(
            &self,
            start: u64,
            end_inclusive: u64,
            dest: &Path,
        ) -> Result<()> {
            std::fs::write(dest, &self.data[start as usize..=end_inclusive as usize])?;
            Ok(())
        }
    }

    fn build_synthetic_zip(files: &[(&str, &[u8], bool)]) -> Vec<u8> {
        let mut out = Vec::new();
        let mut cd = Vec::new();

        for &(name, data, deflate) in files {
            let local_off = out.len() as u32;
            let (method, payload): (u16, Vec<u8>) = if deflate {
                let mut enc = DeflateEncoder::new(Vec::new(), Compression::default());
                enc.write_all(data).unwrap();
                (8, enc.finish().unwrap())
            } else {
                (0, data.to_vec())
            };

            // Local file header
            out.extend_from_slice(&ZIP_LOCAL_HEADER_SIG.to_le_bytes());
            out.extend_from_slice(&20u16.to_le_bytes()); // version
            out.extend_from_slice(&0u16.to_le_bytes()); // flags
            out.extend_from_slice(&method.to_le_bytes());
            out.extend_from_slice(&0u32.to_le_bytes()); // mod time/date
            out.extend_from_slice(&0u32.to_le_bytes()); // crc32
            out.extend_from_slice(&(payload.len() as u32).to_le_bytes());
            out.extend_from_slice(&(data.len() as u32).to_le_bytes());
            out.extend_from_slice(&(name.len() as u16).to_le_bytes());
            out.extend_from_slice(&0u16.to_le_bytes()); // extra len
            out.extend_from_slice(name.as_bytes());
            out.extend_from_slice(&payload);

            // Central directory header
            cd.extend_from_slice(&ZIP_CENTRAL_DIR_SIG.to_le_bytes());
            cd.extend_from_slice(&20u16.to_le_bytes());
            cd.extend_from_slice(&20u16.to_le_bytes());
            cd.extend_from_slice(&0u16.to_le_bytes());
            cd.extend_from_slice(&method.to_le_bytes());
            cd.extend_from_slice(&0u32.to_le_bytes());
            cd.extend_from_slice(&0u32.to_le_bytes());
            cd.extend_from_slice(&(payload.len() as u32).to_le_bytes());
            cd.extend_from_slice(&(data.len() as u32).to_le_bytes());
            cd.extend_from_slice(&(name.len() as u16).to_le_bytes());
            cd.extend_from_slice(&0u16.to_le_bytes());
            cd.extend_from_slice(&0u16.to_le_bytes());
            cd.extend_from_slice(&0u16.to_le_bytes());
            cd.extend_from_slice(&0u16.to_le_bytes());
            cd.extend_from_slice(&0u32.to_le_bytes());
            cd.extend_from_slice(&local_off.to_le_bytes());
            cd.extend_from_slice(name.as_bytes());
        }

        let cd_off = out.len() as u32;
        let cd_size = cd.len() as u32;
        out.extend_from_slice(&cd);

        // EOCD
        out.extend_from_slice(&ZIP_EOCD_SIG.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&(files.len() as u16).to_le_bytes());
        out.extend_from_slice(&(files.len() as u16).to_le_bytes());
        out.extend_from_slice(&cd_size.to_le_bytes());
        out.extend_from_slice(&cd_off.to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
        out
    }

    #[test]
    fn remote_zip_extracts_deflate_and_store_entries() {
        let zip_bytes = build_synthetic_zip(&[
            ("SystemVersion.plist", b"<plist>27.2.1</plist>", true),
            ("022-22150-178.dmg.aea", b"AEA1_RAW_STORE_PAYLOAD", false),
        ]);
        let rzip = RemoteZip::open(SliceRangeReader { data: zip_bytes }).unwrap();
        assert_eq!(rzip.len(), 2);
        assert_eq!(
            rzip.extract_bytes("SystemVersion.plist").unwrap(),
            b"<plist>27.2.1</plist>"
        );
        assert_eq!(
            rzip.extract_bytes("022-22150-178.dmg.aea").unwrap(),
            b"AEA1_RAW_STORE_PAYLOAD"
        );
    }

    #[test]
    fn aea1_header_parse_and_hpke_p256_unwrap_roundtrip() {
        let mut seed = [0u8; 32];
        getrandom::getrandom(&mut seed).unwrap();
        let sk_p256 = p256::SecretKey::from_slice(&seed).unwrap();
        let pem = sk_p256
            .to_pkcs8_pem(p256::pkcs8::LineEnding::LF)
            .unwrap()
            .to_string();

        let sk_r =
            <DhP256HkdfSha256 as hpke::Kem>::PrivateKey::from_bytes(&sk_p256.to_bytes()).unwrap();
        let pk_r = <DhP256HkdfSha256 as hpke::Kem>::sk_to_pk(&sk_r);

        // Use a deterministic RNG for HPKE sender test
        struct DummyRng(u8);
        impl hpke::rand_core::RngCore for DummyRng {
            fn next_u32(&mut self) -> u32 {
                self.0 = self.0.wrapping_add(1);
                0x1122_3300 | (self.0 as u32)
            }
            fn next_u64(&mut self) -> u64 {
                ((self.next_u32() as u64) << 32) | (self.next_u32() as u64)
            }
            fn fill_bytes(&mut self, dest: &mut [u8]) {
                for b in dest {
                    self.0 = self.0.wrapping_add(7);
                    *b = self.0;
                }
            }
            fn try_fill_bytes(
                &mut self,
                dest: &mut [u8],
            ) -> std::result::Result<(), hpke::rand_core::Error> {
                self.fill_bytes(dest);
                Ok(())
            }
        }
        impl hpke::rand_core::CryptoRng for DummyRng {}

        let expected_key = [0xABu8; 32];
        let mut rng = DummyRng(42);
        let (encapped, mut sender_ctx) =
            hpke::setup_sender::<AesGcm256, HkdfSha256, DhP256HkdfSha256, _>(
                &hpke::OpModeS::Base,
                &pk_r,
                b"",
                &mut rng,
            )
            .unwrap();
        let ct = sender_ctx.seal(&expected_key, b"").unwrap();
        let b64 = base64::engine::general_purpose::STANDARD;

        let fcs_json = format!(
            r#"{{"enc-request":"{}","wrapped-key":"{}"}}"#,
            b64.encode(encapped.to_bytes()),
            b64.encode(&ct)
        );

        // Build AEA1 auth header
        let mut auth = Vec::new();
        for (k, v) in [
            ("com.apple.wkms.fcs-key-url", "https://wkms-public.apple.com/fcs-keys/test".as_bytes()),
            ("com.apple.wkms.fcs-response", fcs_json.as_bytes()),
        ] {
            let entry_len = (4 + k.len() + 1 + v.len()) as u32;
            auth.extend_from_slice(&entry_len.to_le_bytes());
            auth.extend_from_slice(k.as_bytes());
            auth.push(0);
            auth.extend_from_slice(v);
        }
        let mut hdr = Vec::new();
        hdr.extend_from_slice(b"AEA1");
        hdr.extend_from_slice(&1u32.to_le_bytes());
        hdr.extend_from_slice(&(auth.len() as u32).to_le_bytes());
        hdr.extend_from_slice(&auth);

        let parsed = parse_aea1_auth_data(&hdr).unwrap();
        assert_eq!(parsed.fcs_key_url, "https://wkms-public.apple.com/fcs-keys/test");
        let unwrapped =
            unwrap_aea1_key_hpke(&pem, &parsed.enc_request, &parsed.wrapped_key).unwrap();
        assert_eq!(unwrapped, expected_key);
    }

    #[test]
    fn selects_target_identity_across_m1_to_m4_and_filters_manifest() {
        let sample_manifest = br#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>BuildIdentities</key>
  <array>
    <dict>
      <key>ApBoardID</key><string>0x24</string>
      <key>ApChipID</key><string>0x8103</string>
      <key>Info</key><dict>
        <key>DeviceClass</key><string>j293ap</string>
        <key>Variant</key><string>macOS Customer</string>
        <key>RestoreBehavior</key><string>Erase</string>
      </dict>
      <key>Manifest</key><dict>
        <key>BaseSystem</key><dict><key>Info</key><dict><key>Path</key><string>022-22150-178.dmg.aea</string></dict></dict>
        <key>iBoot</key><dict><key>Info</key><dict><key>Path</key><string>Firmware/all_flash/iBoot.j293.RELEASE.im4p</string></dict></dict>
      </dict>
    </dict>
    <dict>
      <key>ApBoardID</key><string>0x06</string>
      <key>ApChipID</key><string>0x6041</string>
      <key>Info</key><dict>
        <key>DeviceClass</key><string>j616cap</string>
        <key>Variant</key><string>macOS Customer</string>
        <key>RestoreBehavior</key><string>Erase</string>
      </dict>
      <key>Manifest</key><dict>
        <key>BaseSystem</key><dict><key>Info</key><dict><key>Path</key><string>022-22150-178.dmg.aea</string></dict></dict>
        <key>OS</key><dict><key>Info</key><dict><key>Path</key><string>skip-os.dmg</string></dict></dict>
        <key>Cryptex1,AppOS</key><dict><key>Info</key><dict><key>Path</key><string>skip-cryptex.dmg</string></dict></dict>
        <key>iBoot</key><dict><key>Info</key><dict><key>Path</key><string>Firmware/all_flash/iBoot.j616c.RELEASE.im4p</string></dict></dict>
        <key>DeviceTree</key><dict><key>Info</key><dict><key>Path</key><string>Firmware/all_flash/DeviceTree.j616cap.im4p</string></dict></dict>
      </dict>
    </dict>
  </array>
</dict></plist>"#;

        let matched = select_j616cap_identity(sample_manifest).unwrap();
        assert_eq!(matched.base_system_path, "022-22150-178.dmg.aea");
        assert_eq!(
            matched.component_paths,
            vec![
                "Firmware/all_flash/DeviceTree.j616cap.im4p",
                "Firmware/all_flash/iBoot.j616c.RELEASE.im4p",
            ]
        );

        let m1_query = MacIdentityQuery::new("0x24", "0x8103", "j293ap");
        let matched_m1 = select_target_identity(sample_manifest, &m1_query).unwrap();
        assert_eq!(
            matched_m1.component_paths,
            vec!["Firmware/all_flash/iBoot.j293.RELEASE.im4p"]
        );

        let missing = MacIdentityQuery::new("0x28", "0x8112", "j413ap");
        assert!(select_target_identity(sample_manifest, &missing).is_err());
    }
}
