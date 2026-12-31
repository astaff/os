use std::collections::HashMap;
use std::fs::File;
use std::io::Read;
use std::path::Path;

use base64::Engine as _;
use fips204::ml_dsa_87;
use fips204::traits::{KeyGen, SerDes, Signer, Verifier};
use sha2::{Digest, Sha512};

use crate::error::{CoreError, Result};

/// Default CNSA 2.0 manifest and signature filenames inside a bundle directory.
pub const SHA512SUMS_FILENAME: &str = "SHA512SUMS";
pub const SHA512SUMS_SIG_FILENAME: &str = "SHA512SUMS.sig";
pub const SHA512SUMS_PUB_FILENAME: &str = "SHA512SUMS.pub";

/// Explicit FIPS 204 domain-separation context for pure ML-DSA-87 manifest signing.
pub const MLDSA87_SIGNING_CONTEXT: &[u8] = b"j616c-os-release-v4-mldsa87";

/// Embedded J616c OS release ML-DSA-87 (FIPS 204, NIST Category 5) verifying key
/// (base64-encoded 2,592-byte public key). Used by default when no explicit
/// `--verifying-key` override is provided so tampered bundles cannot swap keys.
pub const EMBEDDED_RELEASE_PUBKEY_B64: &str = include_str!("release-mldsa87.pub");

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ManifestVerification {
    pub files_verified: usize,
    pub signature_verified: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ManifestQuickVerification {
    pub files_present: usize,
    pub signature_verified: bool,
    pub expected_digests: HashMap<String, String>,
}

/// Computes lowercase hex SHA-512 (FIPS 180-4, CNSA 2.0) of a file using a 1 MiB streaming buffer.
pub fn sha512_file(path: &Path) -> Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha512::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

/// Parses standard `sha512sum` format (`<128-hex>  <filename>` or `<128-hex> *<filename>`).
pub fn parse_sha512sums(content: &str) -> Result<Vec<(String, String)>> {
    let mut entries = Vec::new();
    for raw_line in content.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((hash_part, rest)) = line.split_once(char::is_whitespace) else {
            return Err(CoreError::Manifest(format!(
                "malformed SHA512SUMS line: `{raw_line}`"
            )));
        };
        let hash = hash_part.trim().to_ascii_lowercase();
        if hash.len() != 128 || !hash.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(CoreError::Manifest(format!(
                "invalid SHA-512 digest `{hash}` in SHA512SUMS (expected 128 hex chars)"
            )));
        }
        let filename = rest.trim_start().trim_start_matches('*').to_string();
        if filename.is_empty() || filename.contains("..") || filename.starts_with('/') {
            return Err(CoreError::Manifest(format!(
                "unsafe or empty filename `{filename}` in SHA512SUMS"
            )));
        }
        entries.push((hash, filename));
    }
    if entries.is_empty() {
        return Err(CoreError::Manifest("SHA512SUMS contains no entries".into()));
    }
    Ok(entries)
}

fn decode_b64_exact<const N: usize>(input: &str, label: &str) -> Result<[u8; N]> {
    let compact: String = input.chars().filter(|c| !c.is_whitespace()).collect();
    let raw = base64::engine::general_purpose::STANDARD
        .decode(&compact)
        .map_err(|e| CoreError::Manifest(format!("invalid {label} base64: {e}")))?;
    raw.try_into().map_err(|v: Vec<u8>| {
        CoreError::Manifest(format!(
            "{label} must be exactly {N} bytes (got {} bytes)",
            v.len()
        ))
    })
}

/// Generates a fresh FIPS 204 ML-DSA-87 (NIST Category 5) keypair using the OS CSPRNG,
/// returning `(signing_key_b64, verifying_key_b64)`.
pub fn generate_keypair() -> Result<(String, String)> {
    let (pk, sk) = ml_dsa_87::KG::try_keygen()
        .map_err(|e| CoreError::Manifest(format!("ML-DSA-87 keygen failed: {e}")))?;
    let sk_b64 = base64::engine::general_purpose::STANDARD.encode(sk.into_bytes());
    let pk_b64 = base64::engine::general_purpose::STANDARD.encode(pk.into_bytes());
    Ok((sk_b64, pk_b64))
}

/// Signs `manifest_bytes` directly with pure FIPS 204 ML-DSA-87 (not HashML-DSA, per CNSA 2.0)
/// using `MLDSA87_SIGNING_CONTEXT`, returning a base64-encoded 4,627-byte signature.
pub fn sign_manifest_bytes(manifest_bytes: &[u8], signing_key_b64: &str) -> Result<String> {
    let sk_bytes = decode_b64_exact::<{ ml_dsa_87::SK_LEN }>(
        signing_key_b64,
        "ML-DSA-87 signing key",
    )?;
    let sk = ml_dsa_87::PrivateKey::try_from_bytes(sk_bytes)
        .map_err(|e| CoreError::Manifest(format!("invalid ML-DSA-87 signing key: {e}")))?;
    let sig = sk
        .try_sign(manifest_bytes, MLDSA87_SIGNING_CONTEXT)
        .map_err(|e| CoreError::Manifest(format!("ML-DSA-87 signing failed: {e}")))?;
    Ok(base64::engine::general_purpose::STANDARD.encode(sig))
}

/// Verifies a pure FIPS 204 ML-DSA-87 signature over `manifest_bytes` using
/// `verifying_key_b64` and `MLDSA87_SIGNING_CONTEXT`. Fails closed on any mismatch.
pub fn verify_manifest_signature(
    manifest_bytes: &[u8],
    sig_b64: &str,
    verifying_key_b64: &str,
) -> Result<()> {
    let pk_bytes = decode_b64_exact::<{ ml_dsa_87::PK_LEN }>(
        verifying_key_b64,
        "ML-DSA-87 verifying key",
    )?;
    let pk = ml_dsa_87::PublicKey::try_from_bytes(pk_bytes)
        .map_err(|e| CoreError::Manifest(format!("invalid ML-DSA-87 verifying key: {e}")))?;

    let sig_bytes = decode_b64_exact::<{ ml_dsa_87::SIG_LEN }>(
        sig_b64,
        "ML-DSA-87 signature",
    )?;

    if !pk.verify(manifest_bytes, &sig_bytes, MLDSA87_SIGNING_CONTEXT) {
        return Err(CoreError::Manifest(
            "ML-DSA-87 manifest signature verification FAILED".into(),
        ));
    }
    Ok(())
}

/// Shared fail-closed ML-DSA-87 signature verification + `SHA512SUMS` parsing.
fn verify_manifest_signature_and_parse(
    bundle_dir: &Path,
    verifying_key_b64: Option<&str>,
    allow_unsigned_dev: bool,
) -> Result<(bool, Vec<(String, String)>)> {
    let sums_path = bundle_dir.join(SHA512SUMS_FILENAME);
    let manifest_bytes = std::fs::read(&sums_path).map_err(|e| {
        CoreError::Manifest(format!("failed reading {}: {e}", sums_path.display()))
    })?;

    let sig_path = bundle_dir.join(SHA512SUMS_SIG_FILENAME);
    let signature_verified = if sig_path.is_file() {
        let sig_b64 = std::fs::read_to_string(&sig_path).map_err(|e| {
            CoreError::Manifest(format!("failed reading {}: {e}", sig_path.display()))
        })?;
        let key_b64 = verifying_key_b64.unwrap_or(EMBEDDED_RELEASE_PUBKEY_B64);
        verify_manifest_signature(&manifest_bytes, &sig_b64, key_b64)?;
        true
    } else if allow_unsigned_dev {
        false
    } else {
        return Err(CoreError::Manifest(format!(
            "missing ML-DSA-87 signature {} (pass --allow-unsigned-dev only for local dev testing)",
            sig_path.display()
        )));
    };

    let manifest_str = std::str::from_utf8(&manifest_bytes)
        .map_err(|_| CoreError::Manifest("SHA512SUMS is not valid UTF-8".into()))?;
    let entries = parse_sha512sums(manifest_str)?;
    Ok((signature_verified, entries))
}

/// Instant (`<5 ms`) launch-time check: verifies the ML-DSA-87 signature over `SHA512SUMS`,
/// parses all entries, and confirms every listed file exists and is non-empty — without
/// reading/hashing multi-gigabyte payloads like `os-rootfs.img.zst`.
pub fn verify_bundle_manifest_quick(
    bundle_dir: &Path,
    verifying_key_b64: Option<&str>,
    allow_unsigned_dev: bool,
) -> Result<ManifestQuickVerification> {
    let (signature_verified, entries) =
        verify_manifest_signature_and_parse(bundle_dir, verifying_key_b64, allow_unsigned_dev)?;

    let mut expected_digests = HashMap::with_capacity(entries.len());
    for (expected_hash, rel_path) in entries {
        let full_path = bundle_dir.join(&rel_path);
        let meta = std::fs::metadata(&full_path).map_err(|_| {
            CoreError::Manifest(format!("manifest file missing: {}", full_path.display()))
        })?;
        if !meta.is_file() || meta.len() == 0 {
            return Err(CoreError::Manifest(format!(
                "manifest file is empty or not a regular file: {}",
                full_path.display()
            )));
        }
        expected_digests.insert(rel_path, expected_hash);
    }

    Ok(ManifestQuickVerification {
        files_present: expected_digests.len(),
        signature_verified,
        expected_digests,
    })
}

/// Verifies the ML-DSA-87 signature over `SHA512SUMS` and hashes every file EXCEPT those
/// listed in `deferred_files` (which are verified for non-empty presence up front and
/// hashed on the fly during streaming, e.g. `os-rootfs.img.zst`).
pub fn verify_bundle_manifest_except(
    bundle_dir: &Path,
    verifying_key_b64: Option<&str>,
    allow_unsigned_dev: bool,
    deferred_files: &[&str],
) -> Result<ManifestQuickVerification> {
    let (signature_verified, entries) =
        verify_manifest_signature_and_parse(bundle_dir, verifying_key_b64, allow_unsigned_dev)?;

    let mut expected_digests = HashMap::with_capacity(entries.len());
    for (expected_hash, rel_path) in entries {
        let full_path = bundle_dir.join(&rel_path);
        let meta = std::fs::metadata(&full_path).map_err(|_| {
            CoreError::Manifest(format!("manifest file missing: {}", full_path.display()))
        })?;
        if !meta.is_file() || meta.len() == 0 {
            return Err(CoreError::Manifest(format!(
                "manifest file is empty or not a regular file: {}",
                full_path.display()
            )));
        }
        if !deferred_files.iter().any(|&d| d == rel_path) {
            let actual_hash = sha512_file(&full_path)?;
            if actual_hash != expected_hash {
                return Err(CoreError::Manifest(format!(
                    "SHA-512 mismatch for `{rel_path}`: expected {expected_hash}, got {actual_hash}"
                )));
            }
        }
        expected_digests.insert(rel_path, expected_hash);
    }

    Ok(ManifestQuickVerification {
        files_present: expected_digests.len(),
        signature_verified,
        expected_digests,
    })
}

/// Verifies a bundle directory's `SHA512SUMS` + `SHA512SUMS.sig` and every listed file's SHA-512.
///
/// Fail-closed policy:
/// - If `SHA512SUMS.sig` is present, ML-DSA-87 signature verification is ALWAYS enforced
///   (even if `allow_unsigned_dev` is true).
/// - If `SHA512SUMS.sig` is absent and `allow_unsigned_dev` is false, fails closed.
/// - Every file listed in `SHA512SUMS` must exist and match its SHA-512 digest.
pub fn verify_bundle_manifest(
    bundle_dir: &Path,
    verifying_key_b64: Option<&str>,
    allow_unsigned_dev: bool,
) -> Result<ManifestVerification> {
    let quick =
        verify_bundle_manifest_except(bundle_dir, verifying_key_b64, allow_unsigned_dev, &[])?;
    Ok(ManifestVerification {
        files_verified: quick.files_present,
        signature_verified: quick.signature_verified,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mldsa87_sign_and_verify_rejects_tampered_manifest_and_tampered_file() {
        let tmp =
            std::env::temp_dir().join(format!("os-core-verify-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();

        let payload = tmp.join("boot.bin");
        std::fs::write(&payload, b"hello j616c cnsa 2.0").unwrap();
        let digest = sha512_file(&payload).unwrap();
        assert_eq!(digest.len(), 128);

        let sums_content = format!("{digest}  boot.bin\n");
        std::fs::write(tmp.join(SHA512SUMS_FILENAME), &sums_content).unwrap();

        // 1. Missing signature fails closed by default
        assert!(verify_bundle_manifest(&tmp, None, false).is_err());

        // 2. --allow-unsigned-dev passes when signature is absent and hashes match
        let dev_res = verify_bundle_manifest(&tmp, None, true).unwrap();
        assert_eq!(dev_res.files_verified, 1);
        assert!(!dev_res.signature_verified);

        // 3. Sign with pure FIPS 204 ML-DSA-87 -> passes strictly
        let (sk_b64, pk_b64) = generate_keypair().unwrap();
        let sig_b64 = sign_manifest_bytes(sums_content.as_bytes(), &sk_b64).unwrap();
        std::fs::write(tmp.join(SHA512SUMS_SIG_FILENAME), format!("{sig_b64}\n")).unwrap();
        std::fs::write(tmp.join(SHA512SUMS_PUB_FILENAME), format!("{pk_b64}\n")).unwrap();

        let verified = verify_bundle_manifest(&tmp, Some(&pk_b64), false).unwrap();
        assert_eq!(verified.files_verified, 1);
        assert!(verified.signature_verified);

        // 4. Rogue keypair cannot bypass embedded release pubkey when verifying_key_b64 == None
        assert!(verify_bundle_manifest(&tmp, None, false).is_err());

        // 5. Tampering SHA512SUMS fails closed even if allow_unsigned_dev is true
        std::fs::write(
            tmp.join(SHA512SUMS_FILENAME),
            format!("{digest}  boot.bin\n# tampered\n"),
        )
        .unwrap();
        assert!(verify_bundle_manifest(&tmp, Some(&pk_b64), true).is_err());

        // Restore valid SHA512SUMS, then tamper boot.bin -> fails SHA-512 check
        std::fs::write(tmp.join(SHA512SUMS_FILENAME), &sums_content).unwrap();
        std::fs::write(&payload, b"evil j616c").unwrap();
        assert!(verify_bundle_manifest(&tmp, Some(&pk_b64), false).is_err());

        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn quick_verify_checks_sig_and_presence_without_hashing_and_rejects_empty_or_tampered() {
        let tmp =
            std::env::temp_dir().join(format!("os-core-quick-verify-test-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&tmp).unwrap();

        let boot = tmp.join("boot.bin");
        let rootfs = tmp.join("os-rootfs.img.zst");
        std::fs::write(&boot, b"boot-payload").unwrap();
        std::fs::write(&rootfs, b"rootfs-payload").unwrap();

        let boot_hash = sha512_file(&boot).unwrap();
        let rootfs_hash = sha512_file(&rootfs).unwrap();
        let sums = format!("{boot_hash}  boot.bin\n{rootfs_hash}  os-rootfs.img.zst\n");
        std::fs::write(tmp.join(SHA512SUMS_FILENAME), &sums).unwrap();

        let (sk_b64, pk_b64) = generate_keypair().unwrap();
        let sig_b64 = sign_manifest_bytes(sums.as_bytes(), &sk_b64).unwrap();
        std::fs::write(tmp.join(SHA512SUMS_SIG_FILENAME), format!("{sig_b64}\n")).unwrap();

        // Quick verify passes and returns expected digests without hashing rootfs
        let q = verify_bundle_manifest_quick(&tmp, Some(&pk_b64), false).unwrap();
        assert_eq!(q.files_present, 2);
        assert!(q.signature_verified);
        assert_eq!(q.expected_digests.get("os-rootfs.img.zst"), Some(&rootfs_hash));

        // Deferred verify hashes boot.bin immediately and defers os-rootfs.img.zst
        let d = verify_bundle_manifest_except(
            &tmp,
            Some(&pk_b64),
            false,
            &["os-rootfs.img.zst"],
        )
        .unwrap();
        assert_eq!(d.files_present, 2);
        assert_eq!(d.expected_digests.get("os-rootfs.img.zst"), Some(&rootfs_hash));

        // Empty file fails quick verify
        std::fs::write(&rootfs, b"").unwrap();
        assert!(verify_bundle_manifest_quick(&tmp, Some(&pk_b64), false).is_err());

        // Restore non-empty file, tamper SHA512SUMS -> fails quick verify
        std::fs::write(&rootfs, b"rootfs-payload").unwrap();
        std::fs::write(tmp.join(SHA512SUMS_FILENAME), format!("{sums}# bad\n")).unwrap();
        assert!(verify_bundle_manifest_quick(&tmp, Some(&pk_b64), true).is_err());

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
